import { parseWrongAnswerData, type WrongAnswer } from './lib/wrong-answers.ts'
import { parseSavedEssay, type EssayExport, type SavedEssay } from './lib/essay.ts'

export type ReplySources = { title: string; content: string } | null

export type GradioReply = {
  text: string
  sources: ReplySources
  wrongAnswers: WrongAnswer[] | null
  retryQuestionIds: string[] | null
  essay?: SavedEssay | null
}

export type GradioMessage = {
  role: 'user' | 'assistant'
  content: string
  metadata?: { title?: string }
}

export type OcrReply = { ok: boolean; text: string; message: string }

type StreamEvent = { event: string; data: string }

// No answer yet: nothing streamed, or only space/app.py's "已完成檢索（…），正在…" progress line.
export const isPending = (text: string) =>
  !text.trim() || /^\s*(?:已完成檢索（|連線中斷，)/.test(text)

export function splitReply(messages: GradioMessage[]): GradioReply {
  let lastUserIndex = -1
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    if (messages[index].role === 'user') {
      lastUserIndex = index
      break
    }
  }

  const replies = messages
    .slice(lastUserIndex + 1)
    .filter((message) => message.role === 'assistant')
  const wrongAnswerMessage = replies.findLast(
    (message) => message.metadata?.title === '錯題資料',
  )
  const retryQuestionMessage = replies.findLast(
    (message) => message.metadata?.title === '再考題目',
  )
  const essayMessage = replies.findLast(
    (message) => message.metadata?.title === '__essay_payload__',
  )
  const sources = replies.findLast(
    (message) =>
      message !== essayMessage &&
      message.metadata?.title &&
      message.metadata.title !== '錯題資料' &&
      message.metadata.title !== '再考題目',
  )

  return {
    text: replies
      .filter((message) => !message.metadata?.title)
      .map((message) => message.content)
      .join('\n\n'),
    sources: sources
      ? { title: sources.metadata!.title!, content: sources.content }
      : null,
    wrongAnswers: wrongAnswerMessage
      ? parseWrongAnswerData(wrongAnswerMessage.content)
      : null,
    retryQuestionIds: retryQuestionMessage
      ? (() => {
          try {
            const ids: unknown = JSON.parse(retryQuestionMessage.content)
            return Array.isArray(ids) && ids.every((id) => typeof id === 'string')
              ? ids
              : []
          } catch {
            return []
          }
        })()
      : null,
    ...(essayMessage ? { essay: (() => {
      try { return parseSavedEssay(JSON.parse(essayMessage.content)) }
      catch { return null }
    })() } : {}),
  }
}

const getApiRoot = () => {
  if (import.meta.env?.DEV) {
    return import.meta.env.VITE_GRADIO_URL || 'http://127.0.0.1:7860'
  }
  return location.href.split('/gradio_api/')[0]
}

async function callJsonApi<T>(name: string, data: unknown[]): Promise<T> {
  const root = getApiRoot()
  const response = await fetch(`${root}/gradio_api/call/${name}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ data }),
  })
  if (!response.ok) throw new Error('無法連線至回報服務')
  const { event_id: eventId } = (await response.json()) as { event_id?: string }
  if (!eventId) throw new Error('回報服務沒有回傳事件編號')
  const events = await fetch(
    `${root}/gradio_api/call/${name}/${encodeURIComponent(eventId)}`,
  )
  if (!events.ok) throw new Error('無法取得回報結果')
  for await (const event of responseEvents(events)) {
    if (event.event === 'error') throw new Error('回報服務發生錯誤')
    if (event.event === 'complete') {
      const values = JSON.parse(event.data) as unknown[]
      return values[0] as T
    }
  }
  throw new Error('回報服務沒有完成此次請求')
}

let reportStatusRequest: Promise<{ enabled: boolean }> | undefined

export const reportStatus = () =>
  reportStatusRequest ??= callJsonApi<{ enabled: boolean }>('report_status', [])

export const submitErrorReport = (payload: import('./lib/report-error.ts').ReportErrorPayload) =>
  callJsonApi<{ ok: boolean; message: string; url: string | null }>(
    'report_error',
    [payload.question, payload.answer, payload.note, payload.question_ids],
  )

export const reexportEssay = (essay: SavedEssay) =>
  callJsonApi<EssayExport>('reexport_essay', [essay])

const errorMessage = (reason?: string) =>
  `伺服器暫時無法回應，請稍後再試。${reason ? `（原因：${reason}）` : ''}`

const readReason = (value: unknown): string | undefined => {
  if (typeof value === 'string') return value || undefined
  if (value && typeof value === 'object') {
    const detail = value as { error?: unknown; message?: unknown }
    if (typeof detail.error === 'string') return detail.error
    if (typeof detail.message === 'string') return detail.message
    return JSON.stringify(value)
  }
  return undefined
}

export async function recognizeImage(imageDataUrl: string): Promise<OcrReply> {
  const root = getApiRoot()
  const response = await fetch(`${root}/gradio_api/call/ocr_image`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ data: [imageDataUrl] }),
  })
  if (!response.ok) throw new Error(readReason(await response.text()) || '無法連線至辨識服務')
  const { event_id: eventId } = (await response.json()) as { event_id?: string }
  if (!eventId) throw new Error('辨識服務未回傳工作編號')

  const result = await fetch(
    `${root}/gradio_api/call/ocr_image/${encodeURIComponent(eventId)}`,
  )
  if (!result.ok) throw new Error(readReason(await result.text()) || '無法取得辨識結果')
  const frames = (await result.text()).split(/\r?\n\r?\n/)
  const complete = frames.findLast((frame) => /^event: complete/m.test(frame))
  const error = frames.findLast((frame) => /^event: error/m.test(frame))
  const frame = complete || error
  if (!frame) throw new Error('辨識服務未回傳結果')
  const data = frame
    .split(/\r?\n/)
    .filter((line) => line.startsWith('data:'))
    .map((line) => line.slice(5).replace(/^ /, ''))
    .join('\n')
  if (error) throw new Error(readReason(JSON.parse(data)) || data || '辨識失敗')
  const payload: unknown = JSON.parse(data)
  const value = (Array.isArray(payload) ? payload[0] : payload) as Partial<OcrReply> | null
  if (!value || typeof value.ok !== 'boolean' || typeof value.text !== 'string' || typeof value.message !== 'string') {
    throw new Error('辨識服務回傳格式錯誤')
  }
  return value as OcrReply
}

const parseEvent = (frame: string): StreamEvent => {
  const lines = frame.split(/\r?\n/)
  const event = lines
    .find((line) => line.startsWith('event:'))
    ?.slice('event:'.length)
    .trim()
  const data = lines
    .filter((line) => line.startsWith('data:'))
    .map((line) => line.slice('data:'.length).replace(/^ /, ''))
    .join('\n')
  return { event: event || 'message', data }
}

async function* responseEvents(
  response: Response,
): AsyncGenerator<StreamEvent> {
  if (!response.body) throw new Error(errorMessage())
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  while (true) {
    const { value, done } = await reader.read()
    buffer += decoder.decode(value, { stream: !done })
    let boundary: RegExpExecArray | null
    while ((boundary = /\r?\n\r?\n/.exec(buffer))) {
      const frame = buffer.slice(0, boundary.index)
      buffer = buffer.slice(boundary.index + boundary[0].length)
      if (frame.trim()) yield parseEvent(frame)
    }
    if (done) break
  }
  if (buffer.trim()) yield parseEvent(buffer)
}

type ChatJob = { status: 'running' | 'done' | 'error' | 'unknown'; messages: GradioMessage[] }

export type ChatRequest = { question: string; history: GradioMessage[]; fresh: boolean }

// The answer may still be waiting on the server: keep its id so a later page load can fetch it.
export class ConnectionLostError extends Error {}

// 128 random bits; getRandomValues, unlike randomUUID, also works on a plain-http dev address.
export const newJobId = () =>
  Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) =>
    byte.toString(16).padStart(2, '0')).join('')

const RECONNECTING = '連線中斷，正在重新連線…（請先不要重新送出）'

async function callChatJob(jobId: string, request: ChatRequest | null, signal: AbortSignal): Promise<ChatJob> {
  const attempt = new AbortController()
  const stop = () => attempt.abort()
  // a connection cut by a locked phone can hang without an error
  const timer = setTimeout(stop, 20_000)
  signal.addEventListener('abort', stop)
  try {
    const response = await fetch(`${getApiRoot()}/gradio_api/run/chat_job`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        data: [jobId, request?.question ?? null, request?.history ?? null, request?.fresh ?? false],
      }),
      signal: attempt.signal,
    })
    if (!response.ok) throw new Error(`HTTP ${response.status}`)
    return JSON.parse(((await response.json()) as { data: [string] }).data[0]) as ChatJob
  } finally {
    clearTimeout(timer)
    signal.removeEventListener('abort', stop)
  }
}

const wait = (ms: number, signal: AbortSignal) =>
  new Promise<void>((resolve) => {
    const done = () => {
      clearTimeout(timer)
      signal.removeEventListener('abort', done)
      resolve()
    }
    const timer = setTimeout(done, ms)
    signal.addEventListener('abort', done)
  })

// Starts the job (request given) or re-attaches to it (null), then polls: the server works on its own,
// so a locked phone, a dropped network or a reload only delays the next poll.
export async function* followChat(
  jobId: string,
  request: ChatRequest | null,
  signal: AbortSignal,
  // short answers show up at once, long ones cost one small request every two seconds
  delay = (polls: number) => (polls < 10 ? 500 : 2000),
): AsyncGenerator<GradioReply> {
  let reply = splitReply([])
  let failures = 0
  for (let polls = 0; ; polls += 1) {
    if (polls) await wait(delay(polls), signal)
    signal.throwIfAborted()
    let job: ChatJob
    try {
      // resending the same id never starts a second job
      job = await callChatJob(jobId, request, signal)
    } catch {
      signal.throwIfAborted()
      failures += 1
      if (failures >= 90) {
        yield reply // the line promising to reconnect must not be saved as part of the answer
        throw new ConnectionLostError(
          '連不上伺服器。網路恢復後請重新整理頁面；只要伺服器沒有重新啟動，一小時內可以取回答案。')
      }
      if (failures === 2) yield { ...reply, text: [reply.text, RECONNECTING].filter(Boolean).join('\n\n') }
      continue
    }
    if (job.status === 'unknown') {
      throw new Error('找不到這次的回答：網站剛重新啟動，或已超過一小時。請按「重新生成」。')
    }
    if (job.status === 'error') throw new Error('伺服器暫時無法回應，請稍後再試。')
    request = null
    failures = 0
    reply = splitReply(job.messages)
    yield reply
    if (job.status === 'done') return
  }
}

// Sources block format (space/app.py): a line "[題n]", "[條n]", "[網n]", "[判n]", or "[參n]" starts an item; "## " starts a new section.
export function parseSources(markdown: string): Record<string, string> {
  const items: Record<string, string> = {}
  let key = ''
  for (const line of markdown.split('\n')) {
    const marker = /^\[([題條網判參]\d+)\]$/.exec(line.trim())
    if (marker) {
      key = marker[1]
      items[key] = ''
    } else if (line.startsWith('## ')) key = ''
    else if (key) items[key] += `${line}\n`
  }
  return items
}

// Also fixes citations such as "[網1](A)", which markdown would otherwise read as a link to "A".
// shortcut: also rewrites citations inside code spans, switch to a remark plugin if answers start containing code.
export const linkCitations = (text: string) =>
  text.replace(/\[([題條網判參]\d+)\]/g, '[$1](#src-$1)')

// CommonMark leaves "**" literal between a letter and punctuation ("是**「甲」**，"); a hair space on each side makes it bold.
// shortcut: same code-span limit as linkCitations.
export const padBold = (text: string) =>
  text.replace(/\*\*([^*\n]+)\*\*/g, (bold, inner) =>
    /^[\p{P}\p{S}]|[\p{P}\p{S}]$/u.test(inner) ? `\u200A${bold}\u200A` : bold,
  )

// Display only: copy, regenerate, and the history sent to the backend keep the raw text.
export const prepareAnswer = (text: string) => linkCitations(padBold(text))

// "題1"/"條2"/"網3"/"判4"/"參5" for links made by linkCitations, "" otherwise; decodeURIComponent throws on a bad "%".
export function citationId(href = ''): string {
  try {
    return /^#src-([題條網判參]\d+)$/.exec(decodeURIComponent(href))?.[1] ?? ''
  } catch {
    return ''
  }
}
