import assert from 'node:assert/strict'
import { afterEach, beforeEach, test } from 'node:test'
// The runtime itself: resuming relies on its `unstable_resume`, which an upgrade could drop without a type error.
import { LocalThreadRuntimeCore } from '../node_modules/@assistant-ui/core/dist/runtimes/local/local-thread-runtime-core.js'
import { followChat, newJobId, type ChatRequest, type GradioReply } from './gradio.ts'
import { createConversationHistory } from './lib/conversation-history.ts'

type Job = { status: string; messages: { role: 'user' | 'assistant'; content: string }[] }
const realFetch = globalThis.fetch
const request: ChatRequest = { question: '申論題：甲', history: [], fresh: false }
const said = (text: string, status = 'running'): Job => ({
  status,
  messages: [{ role: 'user', content: '問' }, { role: 'assistant', content: text }],
})
let sent: unknown[][] = []

/** Each call takes the next step; an Error is a lost connection, and the last step repeats. */
const serve = (...steps: (Job | Error | number)[]) => {
  globalThis.fetch = (async (_url: string, init: RequestInit) => {
    sent.push(JSON.parse(init.body as string).data)
    const step = steps.length > 1 ? steps.shift()! : steps[0]
    if (step instanceof Error) throw step
    if (typeof step === 'number') return new Response('', { status: step })
    return new Response(JSON.stringify({ data: [JSON.stringify(step)] }))
  }) as typeof fetch
}
const collect = async (id: string, first: ChatRequest | null = request) => {
  const replies: GradioReply[] = []
  let error: unknown
  try {
    for await (const reply of followChat(id, first, new AbortController().signal, () => 0)) replies.push(reply)
  } catch (caught) {
    error = caught
  }
  return { replies, texts: replies.map((reply) => reply.text), error: error as Error | undefined }
}

beforeEach(() => {
  sent = []
  Object.assign(globalThis, { location: { href: 'http://127.0.0.1/gradio_api/file=x/index.html' } })
})
afterEach(() => {
  globalThis.fetch = realFetch
})

test('a lost first response resends the same job, then polls without the question', async () => {
  serve(new TypeError('Load failed'), said('初稿'), said('定稿', 'done'))
  const { texts, error } = await collect('job')
  assert.equal(error, undefined)
  assert.deepEqual(texts, ['初稿', '定稿'])
  assert.deepEqual(sent, [
    ['job', '申論題：甲', [], false], ['job', '申論題：甲', [], false], ['job', null, null, false],
  ])
})

test('a dropped connection is flagged beside the draft, never written into it', async () => {
  serve(said('初稿'), new TypeError('x'), new TypeError('x'), new TypeError('x'), said('定稿', 'done'))
  const { texts, replies } = await collect('job')
  assert.deepEqual(texts, ['初稿', '初稿', '定稿'])
  assert.deepEqual(replies.map((reply) => !!reply.reconnecting), [false, true, false])
})

test('waits an hour for the network, but only minutes for a server that keeps refusing', async () => {
  serve(said('初稿'), ...Array.from({ length: 1000 }, () => new TypeError('x')), said('定稿', 'done'))
  assert.equal((await collect('job')).texts.at(-1), '定稿')
  sent = []
  serve(503)
  assert.match((await collect('job')).error!.message, /伺服器暫時無法回應/)
  assert.equal(sent.length, 90)
})

test('a job the server no longer has, or that failed, is reported and never re-run', async () => {
  serve({ status: 'unknown', messages: [] })
  assert.match((await collect('job', null)).error!.message, /找不到這次的回答/)
  serve({ status: 'error', messages: [] })
  assert.match((await collect('job', null)).error!.message, /伺服器暫時無法回應/)
  assert.equal(sent.length, 2)
})

test('停止 ends a hanging request at once', async () => {
  globalThis.fetch = ((_url: string, init: RequestInit) => new Promise((_resolve, reject) => {
    init.signal!.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
  })) as typeof fetch
  const stop = new AbortController()
  setTimeout(() => stop.abort(), 20)
  await assert.rejects(async () => {
    for await (const _ of followChat('job', request, stop.signal)) { /* nothing arrives */ }
  }, { name: 'AbortError' })
})

test('newJobId is 128 random bits in hex', () => {
  assert.match(newJobId(), /^[0-9a-f]{32}$/)
  assert.notEqual(newJobId(), newJobId())
})

test('a reload in the middle of an answer picks the same job up again', async () => {
  const stored = new Map<string, string>()
  const storage = {
    getItem: (key: string) => stored.get(key) ?? null,
    setItem: (key: string, value: string) => void stored.set(key, value),
    removeItem: (key: string) => void stored.delete(key),
  }
  const openPage = () => {
    const history = createConversationHistory(storage)
    async function* answer(jobId: string, first: ChatRequest | null, parentId: string, signal: AbortSignal) {
      for await (const reply of followChat(jobId, first, signal, () => 5)) {
        yield { content: [{ type: 'text' as const, text: reply.text }] }
      }
      history.setJob(parentId, null)
    }
    history.resume = (({ abortSignal, unstable_parentId }: { abortSignal: AbortSignal; unstable_parentId: string }) =>
      answer(history.getJob(unstable_parentId)!.id, null, unstable_parentId, abortSignal)) as never
    const chatModel = {
      async *run({ abortSignal, unstable_parentId }: { abortSignal: AbortSignal; unstable_parentId: string }) {
        const jobId = newJobId()
        history.setJob(unstable_parentId, { id: jobId, startedAt: 0 })
        yield* answer(jobId, request, unstable_parentId, abortSignal)
      },
    }
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    return new (LocalThreadRuntimeCore as any)({ getModelContext: () => ({}) }, { adapters: { chatModel, history } })
  }
  const pause = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

  serve(said('初稿'))
  const first = openPage()
  await first.__internal_load()
  first.append({
    parentId: null, sourceId: null, runConfig: {}, role: 'user', content: [{ type: 'text', text: '申論題：甲' }],
    attachments: [], metadata: { custom: {} }, createdAt: new Date(),
  }).catch(() => undefined)
  await pause(40)
  const jobId = sent[0][0]
  const onDisk = new Map(stored) // what the phone kept when it killed the page
  first.detach()
  await pause(20)
  stored.clear()
  onDisk.forEach((value, key) => stored.set(key, value))

  sent = []
  serve(said('定稿', 'done'))
  const second = openPage()
  await second.__internal_load()
  for (let i = 0; i < 100 && (second.isRunning || second.messages.length < 2); i += 1) await pause(10)
  assert.deepEqual(sent[0], [jobId, null, null, false])
  assert.equal(second.messages.at(-1).content[0].text, '定稿')
  assert.equal([...stored.keys()].filter((key) => key.includes('.job.')).length, 0)
})
