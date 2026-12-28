import {
  AuiConfig,
  AssistantRuntimeProvider,
  Suggestions,
  useAui,
  useAuiState,
  useLocalRuntime,
  type ChatModelAdapter,
  type ChatModelRunResult,
  type ThreadMessage,
} from '@assistant-ui/react'
import { TooltipProvider } from '@/components/ui/tooltip'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import {
  Thread,
  type ThreadComponents,
} from '@/components/assistant-ui/elements/thread.aui'
import { BookXIcon, CameraIcon, DownloadIcon, SquarePenIcon, XIcon } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import {
  followChat,
  newJobId,
  recognizeImage,
  reexportEssay,
  reportStatus,
  type ChatRequest,
} from './gradio'
import { isSupportedImageDataUrl, MAX_IMAGE_BYTES, thumbnailDimensions } from './lib/photo-ocr'
import {
  createConversationHistory,
  isTransientProgress,
  type AnswerJob,
} from './lib/conversation-history'
import { conversationToMarkdown, exportFilename } from './lib/export-markdown'
import {
  goneQuestionIds,
  isDue,
  readWrongAnswers,
  recordQuiz,
  removeWrongAnswer,
  weakTopics,
  WRONG_ANSWERS_STORAGE_KEY,
  writeWrongAnswers,
  type WrongAnswer,
} from './lib/wrong-answers'
import { hasSavedEssay } from './lib/essay'

const WRONG_ANSWERS_CHANGED = 'wrong-answers-changed'

const saveWrongAnswers = (answers: WrongAnswer[]) => {
  window.localStorage.setItem(WRONG_ANSWERS_STORAGE_KEY, writeWrongAnswers(answers))
  window.dispatchEvent(new Event(WRONG_ANSWERS_CHANGED))
}

const suggestionTexts = [
  '警察何時可以查證身分？',
  '警察職權行使法第 6 條規定什麼？',
  '考古題中的答案和現行法條不同時應如何判斷？',
  // The backend adds ?essay=1 to the iframe src when essay answers are enabled.
  ...(new URLSearchParams(window.location.search).has('essay')
    ? ['申論題：試述警察查證身分之要件及程序。']
    : []),
]

const getText = (message: ThreadMessage) =>
  message.content
    .filter((part) => part.type === 'text')
    .map((part) => part.text)
    .join('')

const stoppedEarly = isTransientProgress

const conversationHistory = createConversationHistory(window.localStorage)

// Shows one server job in the thread, whether just started or picked up again after a reload.
async function* answer(
  job: AnswerJob,
  request: ChatRequest | null,
  parentId: string | null | undefined,
  abortSignal: AbortSignal,
): AsyncGenerator<ChatModelRunResult, void> {
  try {
    const { startedAt } = job // each update replaces the earlier custom metadata: send it every time
    yield { metadata: { custom: { startedAt } } }
    for await (const reply of followChat(job.id, request, abortSignal)) {
      if (request && !reply.wrongAnswers) {
        const gone = goneQuestionIds(request.question, reply.retryQuestionIds)
        if (gone.length) {
          saveWrongAnswers(
            readWrongAnswers(window.localStorage.getItem(WRONG_ANSWERS_STORAGE_KEY))
              .filter((item) => !gone.includes(item.question_id)),
          )
        }
      }
      // sent with the score, again with the explanation and after a reload: saving it twice would bring back
      // items removed meanwhile
      if (reply.wrongAnswers && !job.saved) {
        job = { ...job, saved: true }
        if (parentId != null) conversationHistory.setJob(parentId, job)
        // Grading a 再考一次 quiz also names the retried questions: the ones not wrong again were answered right.
        saveWrongAnswers(recordQuiz(
          readWrongAnswers(window.localStorage.getItem(WRONG_ANSWERS_STORAGE_KEY)),
          reply.wrongAnswers,
          reply.retryQuestionIds ?? [],
          new Date(),
        ))
      }
      yield {
        content: [
          { type: 'text', text: reply.text },
          ...(reply.sources
            ? [{ type: 'reasoning' as const, text: reply.sources.content }]
            : []),
        ],
        metadata: {
          custom: { startedAt, reconnecting: !!reply.reconnecting, ...(reply.essay && { essay: reply.essay }) },
        },
      }
    }
  } finally {
    if (parentId != null) conversationHistory.setJob(parentId, null)
  }
}

// Called by the runtime after load() when a question was still waiting for its answer.
conversationHistory.resume = ({ abortSignal, unstable_parentId }) =>
  answer(conversationHistory.getJob(unstable_parentId ?? '')!, null, unstable_parentId, abortSignal)

const adapter: ChatModelAdapter = {
  async *run({ messages, abortSignal, unstable_parentId }) {
    // running an answered question again is 重新生成, which must skip the answer cache
    const fresh = unstable_parentId != null && conversationHistory.hasAnswer(unstable_parentId)
    let questionIndex = -1
    for (let index = messages.length - 1; index >= 0; index -= 1) {
      if (messages[index].role === 'user') {
        questionIndex = index
        break
      }
    }

    const question =
      questionIndex < 0 ? '' : getText(messages[questionIndex])
    const history = messages.flatMap((message, index) => {
      if (
        index === questionIndex ||
        (message.role !== 'user' && message.role !== 'assistant') ||
        // a progress line is not something the assistant said
        stoppedEarly(message)
      ) {
        return []
      }
      return [{ role: message.role, content: getText(message) }]
    })

    const job = { id: newJobId(), startedAt: Date.now() }
    if (unstable_parentId != null) conversationHistory.setJob(unstable_parentId, job)
    yield* answer(job, { question, history, fresh }, unstable_parentId, abortSignal)
  },
}

const config = AuiConfig({ suggestions: Suggestions(suggestionTexts) })

const UndoNewConversation = () => {
  const aui = useAui()
  const [available, setAvailable] = useState(() => conversationHistory.hasCleared())
  if (!available) return null
  return (
    <button
      type="button"
      className="mt-3 self-start rounded-lg border px-3 py-2 text-sm hover:bg-accent"
      onClick={() => {
        setAvailable(false)
        void conversationHistory.restore().then((repository) => {
          if (repository) aui.thread.import(repository)
        })
      }}
    >
      復原上一個對話
    </button>
  )
}

const Welcome = () => (
  <div className="aui-thread-welcome-root mb-6 flex flex-col px-2">
    <p className="aui-thread-welcome-message-inner fade-in slide-in-from-bottom-1 animate-in fill-mode-both text-2xl font-medium tracking-tight duration-200">
      警察考古題 AI 助理
    </p>
    <p className="mt-2 text-sm text-muted-foreground">
      AI 回答僅供參考，請以考選部公告與現行條文為準。
    </p>
    <UndoNewConversation />
  </div>
)

const SourcesGroup: NonNullable<ThreadComponents['ReasoningGroup']> = ({
  children,
}) => (
  <details className="my-2 rounded-lg border px-3 py-2 text-sm">
    <summary className="cursor-pointer font-medium">本輪參考來源</summary>
    <div className="mt-3">{children}</div>
  </details>
)

const runtimeOptions = { adapters: { history: conversationHistory } }

const ThreadControls = () => {
  const aui = useAui()
  const hasMessages = useAuiState((s) => s.thread.messages.length > 0)
  const isRunning = useAuiState((s) => s.thread.isRunning === true)
  const [wrongAnswers, setWrongAnswers] = useState(() =>
    readWrongAnswers(window.localStorage.getItem(WRONG_ANSWERS_STORAGE_KEY)),
  )
  const [wrongAnswersOpen, setWrongAnswersOpen] = useState(false)
  const [ocrBusy, setOcrBusy] = useState(false)
  const [ocrStatus, setOcrStatus] = useState<{ text: string; ok: boolean } | null>(null)
  const fileInput = useRef<HTMLInputElement>(null)

  useEffect(() => {
    void reportStatus().catch(() => undefined)
    const refresh = () =>
      setWrongAnswers(readWrongAnswers(window.localStorage.getItem(WRONG_ANSWERS_STORAGE_KEY)))
    window.addEventListener(WRONG_ANSWERS_CHANGED, refresh)
    window.addEventListener('storage', refresh)
    return () => {
      window.removeEventListener(WRONG_ANSWERS_CHANGED, refresh)
      window.removeEventListener('storage', refresh)
    }
  }, [])

  const newConversation = async () => {
    // cleared first: the welcome screen offers the undo only if it finds the old conversation
    await conversationHistory.clear()
    aui.thread.reset()
    void aui.composer.reset()
  }

  const exportMarkdown = () => {
    const markdown = conversationToMarkdown(aui.thread.getState().messages)
    // The BOM keeps Windows Notepad reading the file as UTF-8.
    const url = URL.createObjectURL(
      new Blob(['\uFEFF' + markdown], {
        type: 'text/markdown;charset=utf-8',
      }),
    )
    const link = document.createElement('a')
    link.href = url
    link.download = exportFilename(new Date())
    link.click()
    URL.revokeObjectURL(url)
  }

  const recognizeSelectedImage = async (file?: File) => {
    if (!file) return
    setOcrBusy(true)
    setOcrStatus(null)
    try {
      let imageDataUrl: string
      if (file.size > MAX_IMAGE_BYTES) {
        const objectUrl = URL.createObjectURL(file)
        try {
          const image = new Image()
          image.src = objectUrl
          await image.decode()
          const size = thumbnailDimensions(image.naturalWidth, image.naturalHeight)
          const canvas = document.createElement('canvas')
          canvas.width = size.width
          canvas.height = size.height
          const context = canvas.getContext('2d')
          if (!context) throw new Error('瀏覽器無法處理這張圖片')
          context.drawImage(image, 0, 0, size.width, size.height)
          const blob = await new Promise<Blob>((resolve, reject) =>
            canvas.toBlob((value) => value ? resolve(value) : reject(new Error('圖片縮圖失敗')), 'image/jpeg', 0.85),
          )
          if (blob.size > MAX_IMAGE_BYTES) throw new Error('縮圖後仍超過 5 MB，請改選較小的圖片')
          imageDataUrl = await new Promise<string>((resolve, reject) => {
            const reader = new FileReader()
            reader.onload = () => typeof reader.result === 'string' ? resolve(reader.result) : reject(new Error('圖片讀取失敗'))
            reader.onerror = () => reject(new Error('圖片讀取失敗'))
            reader.readAsDataURL(blob)
          })
        } finally {
          URL.revokeObjectURL(objectUrl)
        }
      } else {
        imageDataUrl = await new Promise<string>((resolve, reject) => {
          const reader = new FileReader()
          reader.onload = () => typeof reader.result === 'string' ? resolve(reader.result) : reject(new Error('圖片讀取失敗'))
          reader.onerror = () => reject(new Error('圖片讀取失敗'))
          reader.readAsDataURL(file)
        })
      }
      if (!isSupportedImageDataUrl(imageDataUrl)) throw new Error('圖片格式不支援，請選擇 JPEG、PNG 或 WEBP 圖片')
      const result = await recognizeImage(imageDataUrl)
      if (!result.ok) throw new Error(result.message)
      const currentText = aui.composer.getState().text
      aui.composer.setText(currentText ? `${currentText}\n${result.text}` : result.text)
      setOcrStatus({ text: '已辨識，請確認文字後再送出', ok: true })
    } catch (error) {
      setOcrStatus({
        text: error instanceof Error ? error.message : '圖片辨識失敗，請稍後再試',
        ok: false,
      })
    } finally {
      setOcrBusy(false)
      if (fileInput.current) fileInput.current.value = ''
    }
  }

  const now = new Date()
  // longest overdue first, so the 30-question limit never keeps postponing the same ones
  const dueIds = wrongAnswers
    .filter((item) => isDue(item, now))
    .sort((a, b) => (a.due ?? 0) - (b.due ?? 0))
    .map((item) => item.question_id)

  const retryWrongAnswers = (ids: string[]) => {
    if (!ids.length) return
    aui.composer.setText(`再考一次：${ids.slice(0, 30).join(',')}`)
    aui.composer.send()
    setWrongAnswersOpen(false)
  }

  const removeAnswer = (questionId: string) => {
    saveWrongAnswers(removeWrongAnswer(wrongAnswers, questionId))
  }

  const clearWrongAnswers = () => saveWrongAnswers([])

  return (
    <>
      <div className="flex flex-col items-start">
        <div className="flex items-center gap-1.5">
          <Button
            type="button"
            variant="ghost"
            size="lg"
            className="text-muted-foreground h-10 max-[420px]:w-10 max-[420px]:px-0"
            disabled={isRunning}
            onClick={newConversation}
          >
            <SquarePenIcon aria-hidden="true" />
            <span className="max-[420px]:sr-only">新對話</span>
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="lg"
            className="text-muted-foreground h-10 max-[420px]:w-10 max-[420px]:px-0"
            disabled={!hasMessages}
            onClick={exportMarkdown}
          >
            <DownloadIcon aria-hidden="true" />
            <span className="max-[420px]:sr-only">匯出對話</span>
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="lg"
            className="text-muted-foreground h-10 max-[420px]:w-10 max-[420px]:px-0"
            aria-label={`錯題本（${wrongAnswers.length}），今天該複習 ${dueIds.length} 題`}
            onClick={() => setWrongAnswersOpen(true)}
          >
            <BookXIcon aria-hidden="true" />
            <span className="max-[420px]:sr-only">錯題本 ({wrongAnswers.length})</span>
            {dueIds.length > 0 && (
              <span aria-hidden="true" className="bg-destructive size-2 rounded-full" />
            )}
          </Button>
          <input
            ref={fileInput}
            className="sr-only"
            type="file"
            accept="image/jpeg,image/png,image/webp"
            aria-label="選擇題目圖片"
            onChange={(event) => void recognizeSelectedImage(event.currentTarget.files?.[0])}
          />
          <Button
            type="button"
            variant="ghost"
            size="lg"
            className="text-muted-foreground h-10 max-[420px]:w-10 max-[420px]:px-0"
            aria-label={ocrBusy ? '辨識中…' : '拍照或選圖辨識題目'}
            disabled={ocrBusy || isRunning}
            onClick={() => fileInput.current?.click()}
          >
            <CameraIcon aria-hidden="true" />
            <span className="max-[420px]:sr-only">{ocrBusy ? '辨識中…' : '拍照或選圖'}</span>
          </Button>
        </div>
        {ocrStatus && (
          <p role="status" aria-live="polite" className={`mt-1 text-xs ${ocrStatus.ok ? 'text-muted-foreground' : 'text-destructive'}`}>
            {ocrStatus.text}
          </p>
        )}
        {ocrBusy && !ocrStatus && (
          <p role="status" aria-live="polite" className="mt-1 text-xs text-muted-foreground">辨識中…</p>
        )}
      </div>
      <Dialog open={wrongAnswersOpen} onOpenChange={setWrongAnswersOpen}>
        <DialogContent animated={false} className="max-h-[calc(100dvh-2rem)] overflow-y-auto sm:max-w-lg" aria-describedby={undefined}>
          <DialogHeader>
            <DialogTitle>錯題本（{wrongAnswers.length}）</DialogTitle>
          </DialogHeader>
          {wrongAnswers.length > 0 && (
            <div className="space-y-3">
              <Button type="button" size="lg" className="h-10 w-full" disabled={!dueIds.length || isRunning} onClick={() => retryWrongAnswers(dueIds)}>
                {dueIds.length ? `複習今天到期的 ${dueIds.length} 題${dueIds.length > 30 ? '（先考 30 題）' : ''}` : '今天沒有到期的題目'}
              </Button>
              <p className="text-muted-foreground text-xs">
                答對後隔 3、7、21 天再考，到期時連續答對 4 次就移出；答錯從隔天重新開始。提早練習答對不計次。
              </p>
              <div>
                <p className="text-sm font-medium">最常錯的範圍（點一下只考這些）</p>
                <div className="mt-1 flex flex-wrap gap-2">
                  {weakTopics(wrongAnswers).slice(0, 6).map((topic) => (
                    <Button key={topic.name} type="button" variant="outline" size="sm" className="h-auto min-h-10 max-w-full whitespace-normal text-left" disabled={isRunning} onClick={() => retryWrongAnswers([...topic.ids].reverse())}>
                      {topic.name} {topic.ids.length} 題
                    </Button>
                  ))}
                </div>
              </div>
            </div>
          )}
          <div className="max-h-[40dvh] space-y-2 overflow-y-auto pr-1">
            {wrongAnswers.length ? (
              [...wrongAnswers].reverse().map((item) => (
                <div key={item.question_id} className="flex items-start gap-2 rounded-md border p-3">
                  <div className="min-w-0 flex-1">
                    <p className="text-muted-foreground">
                      {item.year ?? '未解析'}／{item.category || '未解析'}／{item.subject || '未解析'}／第 {item.number ?? '未解析'} 題
                    </p>
                    <p className="mt-1 break-words">{item.stem}</p>
                    <p className="text-muted-foreground mt-1 text-xs">
                      {isDue(item, now) ? '今天複習' : `${new Date(item.due!).toLocaleDateString('zh-TW', { month: 'numeric', day: 'numeric' })} 複習`}
                      ・已連續答對 {item.stage ?? 0} 次
                    </p>
                  </div>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="size-10 shrink-0"
                    aria-label="從錯題本移除"
                    title="移除"
                    onClick={() => removeAnswer(item.question_id)}
                  >
                    <XIcon aria-hidden="true" />
                  </Button>
                </div>
              ))
            ) : (
              <p className="text-muted-foreground py-6 text-center">錯題本目前是空的。</p>
            )}
          </div>
          <div className="flex flex-wrap justify-between gap-2 border-t pt-3">
            <Button type="button" variant="ghost" size="lg" className="h-10" disabled={!wrongAnswers.length} onClick={clearWrongAnswers}>
              清空錯題本
            </Button>
            <Button type="button" variant="outline" size="lg" className="h-10" disabled={!wrongAnswers.length || isRunning} onClick={() => retryWrongAnswers(wrongAnswers.map((item) => item.question_id).reverse())}>
              考最近的錯題（最多 30 題）
            </Button>
          </div>
        </DialogContent>
      </Dialog>
    </>
  )
}

const EssayReexport = () => {
  const aui = useAui()
  const message = useAuiState((s) => s.message)
  const essayValue = useAuiState((s) => s.message.metadata.custom.essay)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [files, setFiles] = useState<{ format: 'pdf' | 'docx'; url: string }[]>([])
  if (!hasSavedEssay(essayValue)) return null

  const reexport = async () => {
    setBusy(true)
    setError('')
    try {
      const result = await reexportEssay(essayValue)
      if (!result.ok) {
        setError(result.message || '重新產生檔案失敗，請稍後再試。')
        return
      }
      const links = result.files.map((file) =>
        `[下載 ${file.format === 'pdf' ? 'PDF' : 'Word'}](${file.url.replaceAll(')', '%29')})`,
      )
      if (!links.length) {
        setError('檔案已產生，但服務沒有提供下載連結。')
        return
      }
      const current = aui.thread.getState().messages.find((item) => item.id === message.id)
      if (!current || current.role !== 'assistant') throw new Error('message not found')
      let textUpdated = false
      const content = current.content.map((part) => {
        if (part.type !== 'text' || textUpdated) return part
        textUpdated = true
        return { ...part, text: `${part.text}\n\n重新產生的檔案：${links.join('　')}` }
      })
      const updated: ThreadMessage = { ...current, content } as ThreadMessage
      await conversationHistory.update!({ parentId: message.parentId, message: updated })
      // the saved history alone only shows after a reload; copy/export read the live thread
      const repository = aui.thread.export()
      aui.thread.import({
        ...repository,
        messages: repository.messages.map((item) =>
          item.message.id === message.id ? { ...item, message: updated } : item),
      })
      setFiles(result.files)
    } catch {
      setError('重新產生檔案失敗，請稍後再試。')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="ms-2 flex flex-wrap items-center gap-2">
      <Button type="button" variant="outline" size="sm" disabled={busy} onClick={reexport}>
        {busy ? '正在重新產生…' : '重新產生 PDF／Word'}
      </Button>
      {files.map((file) => (
        <a key={file.format} href={file.url} target="_blank" rel="noreferrer" className="text-sm underline">
          下載 {file.format === 'pdf' ? 'PDF' : 'Word'}
        </a>
      ))}
      {error && <span role="status" className="text-sm text-destructive">{error}</span>}
    </div>
  )
}

const threadComponents: ThreadComponents = {
  Welcome,
  ReasoningGroup: SourcesGroup,
  AssistantMessageExtra: EssayReexport,
  ComposerExtra: ThreadControls,
}

function App() {
  const runtime = useLocalRuntime(adapter, runtimeOptions)

  return (
    <AssistantRuntimeProvider runtime={runtime} config={config}>
      <TooltipProvider>
        <div className="h-dvh">
          <Thread components={threadComponents} />
        </div>
      </TooltipProvider>
    </AssistantRuntimeProvider>
  )
}

export default App
