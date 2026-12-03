import {
  AuiConfig,
  AssistantRuntimeProvider,
  Suggestions,
  useAui,
  useAuiState,
  useLocalRuntime,
  type ChatModelAdapter,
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
import { BookXIcon, DownloadIcon, SquarePenIcon, XIcon } from 'lucide-react'
import { useEffect, useState } from 'react'
import { reportStatus, streamChat } from './gradio'
import {
  createConversationHistory,
  isTransientProgress,
} from './lib/conversation-history'
import { conversationToMarkdown, exportFilename } from './lib/export-markdown'
import {
  mergeWrongAnswers,
  readWrongAnswers,
  removeWrongAnswer,
  removeWrongAnswers,
  WRONG_ANSWERS_STORAGE_KEY,
  writeWrongAnswers,
  type WrongAnswer,
} from './lib/wrong-answers'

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

// Questions already answered once: running one again is 重新生成, which must skip the answer cache.
const answered = new Set<string>()

const stoppedEarly = isTransientProgress

const adapter: ChatModelAdapter = {
  async *run({ messages, abortSignal, unstable_parentId }) {
    const fresh = unstable_parentId != null && answered.has(unstable_parentId)
    if (unstable_parentId != null) answered.add(unstable_parentId)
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

    for await (const reply of streamChat(question, history, abortSignal, fresh)) {
      if (reply.wrongAnswers) {
        let answers = mergeWrongAnswers(
          readWrongAnswers(window.localStorage.getItem(WRONG_ANSWERS_STORAGE_KEY)),
          reply.wrongAnswers,
        )
        // Grading a 再考一次 quiz also names the retried questions: the ones not wrong again were answered right.
        if (reply.retryQuestionIds) {
          const wrongIds = new Set(reply.wrongAnswers.map((item) => item.question_id))
          answers = removeWrongAnswers(
            answers,
            reply.retryQuestionIds.filter((id) => !wrongIds.has(id)),
          )
        }
        saveWrongAnswers(answers)
      }
      yield {
        content: [
          { type: 'text', text: reply.text },
          ...(reply.sources
            ? [{ type: 'reasoning' as const, text: reply.sources.content }]
            : []),
        ],
      }
    }
  },
}

const config = AuiConfig({ suggestions: Suggestions(suggestionTexts) })

const Welcome = () => (
  <div className="aui-thread-welcome-root mb-6 flex flex-col px-2">
    <p className="aui-thread-welcome-message-inner fade-in slide-in-from-bottom-1 animate-in fill-mode-both text-2xl font-medium tracking-tight duration-200">
      警察考古題 AI 助理
    </p>
    <p className="mt-2 text-sm text-muted-foreground">
      AI 回答僅供參考，請以考選部公告與現行條文為準。
    </p>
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

const conversationHistory = createConversationHistory(window.localStorage)
const runtimeOptions = { adapters: { history: conversationHistory } }

const ThreadControls = () => {
  const aui = useAui()
  const hasMessages = useAuiState((s) => s.thread.messages.length > 0)
  const isRunning = useAuiState((s) => s.thread.isRunning === true)
  const [wrongAnswers, setWrongAnswers] = useState(() =>
    readWrongAnswers(window.localStorage.getItem(WRONG_ANSWERS_STORAGE_KEY)),
  )
  const [wrongAnswersOpen, setWrongAnswersOpen] = useState(false)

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

  const newConversation = () => {
    aui.thread.reset()
    void aui.composer.reset()
    void conversationHistory.clear()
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

  const retryWrongAnswers = () => {
    const ids = wrongAnswers.slice(-30).reverse().map((item) => item.question_id)
    if (!ids.length) return
    aui.composer.setText(`再考一次：${ids.join(',')}`)
    aui.composer.send()
    setWrongAnswersOpen(false)
  }

  const removeAnswer = (questionId: string) => {
    saveWrongAnswers(removeWrongAnswer(wrongAnswers, questionId))
  }

  const clearWrongAnswers = () => saveWrongAnswers([])

  return (
    <>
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
        aria-label={`錯題本（${wrongAnswers.length}）`}
        onClick={() => setWrongAnswersOpen(true)}
      >
        <BookXIcon aria-hidden="true" />
        <span className="max-[420px]:sr-only">錯題本 ({wrongAnswers.length})</span>
      </Button>
      <Dialog open={wrongAnswersOpen} onOpenChange={setWrongAnswersOpen}>
        <DialogContent animated={false} className="sm:max-w-lg" aria-describedby={undefined}>
          <DialogHeader>
            <DialogTitle>錯題本（{wrongAnswers.length}）</DialogTitle>
          </DialogHeader>
          <div className="max-h-[60dvh] space-y-2 overflow-y-auto pr-1">
            {wrongAnswers.length ? (
              [...wrongAnswers].reverse().map((item) => (
                <div key={item.question_id} className="flex items-start gap-2 rounded-md border p-3">
                  <div className="min-w-0 flex-1">
                    <p className="text-muted-foreground">
                      {item.year ?? '未解析'}／{item.category || '未解析'}／{item.subject || '未解析'}／第 {item.number ?? '未解析'} 題
                    </p>
                    <p className="mt-1 break-words">{item.stem}</p>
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
            <Button type="button" variant="outline" size="lg" className="h-10" disabled={!wrongAnswers.length || isRunning} onClick={retryWrongAnswers}>
              再考一次（最多 30 題）
            </Button>
          </div>
        </DialogContent>
      </Dialog>
    </>
  )
}

const threadComponents: ThreadComponents = {
  Welcome,
  ReasoningGroup: SourcesGroup,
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
