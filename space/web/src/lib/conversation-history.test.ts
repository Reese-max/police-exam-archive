import assert from 'node:assert/strict'
import { test } from 'node:test'
import type { ThreadMessage } from '@assistant-ui/react'
import {
  CONVERSATION_STORAGE_KEY,
  createConversationHistory,
  deserializeConversation,
  isTransientProgress,
  serializeConversation,
  upsertConversationItem,
} from './conversation-history.ts'

const userMessage = (id: string, text: string): ThreadMessage => ({
  id,
  role: 'user',
  createdAt: new Date('2026-12-03T10:00:00Z'),
  content: [{ type: 'text', text }],
  attachments: [],
  metadata: { custom: {} },
})

const assistantMessage = (
  id: string,
  text: string,
  extra?: Partial<ThreadMessage>,
): ThreadMessage => ({
  id,
  role: 'assistant',
  createdAt: new Date('2026-12-03T10:01:00Z'),
  content: [{ type: 'text', text }],
  status: { type: 'complete', reason: 'stop' },
  metadata: {
    unstable_state: null,
    unstable_annotations: [],
    unstable_data: [],
    steps: [],
    custom: {},
  },
  ...extra,
})

const cancelledProgress = (id: string): ThreadMessage =>
  assistantMessage(id, '已完成檢索（5 題考題、3 條條文），正在整理回答…', {
    status: { type: 'incomplete', reason: 'cancelled' },
  })

const fakeStorage = () => {
  const map = new Map<string, string>()
  return {
    getItem: (key: string) => map.get(key) ?? null,
    setItem: (key: string, value: string) => void map.set(key, value),
    removeItem: (key: string) => void map.delete(key),
    dump: () => map.get(CONVERSATION_STORAGE_KEY) ?? null,
  }
}

test('isTransientProgress only matches a cancelled progress line', () => {
  assert.equal(isTransientProgress(cancelledProgress('a1')), true)
  assert.equal(
    isTransientProgress(
      assistantMessage('a2', '結論：可以拒絕。[條1]', {
        status: { type: 'incomplete', reason: 'cancelled' },
      }),
    ),
    false,
  )
  assert.equal(isTransientProgress(assistantMessage('a3', '回答')), false)
  assert.equal(isTransientProgress(userMessage('u1', '問題')), false)
})

test('serialize then deserialize restores messages incl. sources part', () => {
  const repository = {
    headId: 'a1',
    messages: [
      { parentId: null, message: userMessage('u1', '問題一') },
      {
        parentId: 'u1',
        message: assistantMessage('a1', '回答一', {
          content: [
            { type: 'text', text: '回答一' },
            { type: 'reasoning', text: '## 相關現行條文\n\n[條1]\n\n條文' },
          ],
        }),
      },
      { parentId: 'a1', message: userMessage('u2', '追問') },
      {
        parentId: 'u2',
        message: assistantMessage('a2', '回答二'),
        runConfig: { custom: { k: 1 } },
      },
    ],
  }
  const restored = deserializeConversation(serializeConversation(repository))
  assert.equal(restored.headId, 'a1')
  assert.equal(restored.messages.length, 4)
  assert.deepEqual(restored.messages[0].message, userMessage('u1', '問題一'))
  assert.deepEqual(restored.messages[1].message.content[1], {
    type: 'reasoning',
    text: '## 相關現行條文\n\n[條1]\n\n條文',
  })
  assert.deepEqual(restored.messages[3].runConfig, { custom: { k: 1 } })
  assert.ok(restored.messages[1].message.createdAt instanceof Date)
})

test('saved essay JSON follows its assistant message through conversation restore', () => {
  const essay = { question: '原題', title: '題目', sections: [{ heading: '一、理由', text: '說明' }] }
  const stored = assistantMessage('essay', '擬答', {
    metadata: {
      unstable_state: null, unstable_annotations: [], unstable_data: [], steps: [],
      custom: { essay },
    },
  })
  const repository = deserializeConversation(serializeConversation({
    headId: 'essay', messages: [{ parentId: null, message: stored }],
  }))
  assert.deepEqual(repository.messages[0].message.metadata.custom.essay, essay)
})

test('deserializeConversation ignores broken content instead of throwing', () => {
  const empty = { headId: null, messages: [] }
  for (const raw of [
    null,
    '',
    'not json',
    '[1,2]',
    '"text"',
    '{"messages":"x"}',
    '{"v":1}',
  ]) {
    assert.deepEqual(deserializeConversation(raw), empty)
  }
})

test('deserializeConversation drops malformed and orphaned entries', () => {
  const raw = JSON.stringify({
    v: 1,
    headId: 'missing-head',
    messages: [
      { parentId: null, message: userMessage('u1', '問題') },
      { parentId: 'ghost', message: assistantMessage('a1', '孤兒') },
      { parentId: 'u1', message: { id: 'bad', role: 'assistant' } },
      { parentId: 'u1', message: assistantMessage('a2', '回答') },
    ],
  })
  const repository = deserializeConversation(raw)
  assert.deepEqual(
    repository.messages.map((item) => item.message.id),
    ['u1', 'a2'],
  )
  // head pointed at a message that is not stored: fall back to the last leaf.
  assert.equal(repository.headId, 'a2')
})

test('upsert keeps a stopped progress line: later messages hang from it', () => {
  let repository = upsertConversationItem(
    { headId: null, messages: [] },
    { parentId: null, message: userMessage('u1', '問題') },
    true,
  )
  repository = upsertConversationItem(
    repository,
    { parentId: 'u1', message: cancelledProgress('a1') },
    true,
  )
  assert.deepEqual(
    repository.messages.map((item) => item.message.id),
    ['u1', 'a1'],
  )
  assert.equal(repository.headId, 'a1')
})

test('upsert skips messages that are still running or paused', () => {
  const running = assistantMessage('a1', '寫到一半', {
    status: { type: 'running' },
  })
  const repository = upsertConversationItem(
    { headId: null, messages: [] },
    { parentId: null, message: running },
    true,
  )
  assert.equal(repository.messages.length, 0)
})

test('history adapter persists, updates, deletes, and clears', async () => {
  const storage = fakeStorage()
  const history = createConversationHistory(storage)

  await history.append({ parentId: null, message: userMessage('u1', '問題') })
  await history.append({ parentId: 'u1', message: assistantMessage('a1', '回答') })
  let repository = await history.load()
  assert.equal(repository.headId, 'a1')
  assert.equal(repository.messages.length, 2)

  await history.update!({
    parentId: 'u1',
    message: assistantMessage('a1', '回答（更新）'),
  })
  repository = await history.load()
  assert.equal(repository.messages[1].message.content[0].type, 'text')
  assert.equal(
    (repository.messages[1].message.content[0] as { text: string }).text,
    '回答（更新）',
  )
  assert.equal(repository.headId, 'a1')

  await history.delete!([
    { parentId: 'u1', message: assistantMessage('a1', '回答（更新）') },
  ])
  repository = await history.load()
  assert.deepEqual(
    repository.messages.map((item) => item.message.id),
    ['u1'],
  )
  assert.equal(repository.headId, 'u1')

  await history.clear()
  assert.equal(storage.dump(), null)
  assert.deepEqual(await history.load(), { headId: null, messages: [] })

  await history.append({ parentId: null, message: userMessage('u2', '新問題') })
  repository = await history.load()
  assert.equal(repository.headId, 'u2')
})

test('history adapter ignores stored garbage on load', async () => {
  const storage = fakeStorage()
  storage.setItem(CONVERSATION_STORAGE_KEY, '{oops')
  const history = createConversationHistory(storage)
  assert.deepEqual(await history.load(), { headId: null, messages: [] })
})

test('questions asked after 停止 survive a reload', async () => {
  const history = createConversationHistory(fakeStorage())
  await history.append({ parentId: null, message: userMessage('u1', '問題') })
  await history.append({ parentId: 'u1', message: cancelledProgress('a1') })
  await history.append({ parentId: 'a1', message: userMessage('u2', '再問') })
  await history.append({ parentId: 'u2', message: assistantMessage('a2', '回答') })
  const repository = await history.load()
  assert.deepEqual(repository.messages.map((item) => item.message.id), ['u1', 'a1', 'u2', 'a2'])
})

test('load resumes only the question still waiting at the end', async () => {
  const history = createConversationHistory(fakeStorage())
  await history.append({ parentId: null, message: userMessage('u1', '問題') })
  history.setJob('u1', { id: 'job-1', startedAt: 1 })
  assert.equal(history.hasAnswer('u1'), false)
  let repository = await history.load()
  assert.equal(repository.unstable_resume, true)
  assert.equal(repository.headId, 'u1')

  // 重新生成: the old answer is still the head while the new one runs
  await history.append({ parentId: 'u1', message: assistantMessage('a1', '舊回答') })
  repository = await history.load()
  assert.equal(repository.unstable_resume, true)
  assert.equal(repository.headId, 'u1')

  // the conversation moved on: an old job must not pull it back
  await history.append({ parentId: 'a1', message: userMessage('u2', '再問') })
  await history.append({ parentId: 'u2', message: assistantMessage('a2', '回答') })
  repository = await history.load()
  assert.equal(repository.unstable_resume, undefined)
  assert.equal(repository.headId, 'a2')

  history.setJob('u1', null)
  assert.equal(history.getJob('u1'), null)
  // 重新生成 asks for a new answer whenever the question already has one, also after a reload
  assert.equal(history.hasAnswer('u1'), true)
})

test('the error text survives a reload', () => {
  const failed = (error: unknown) => assistantMessage('a1', '', {
    status: { type: 'incomplete', reason: 'error', error } as never,
  })
  const reload = (error: unknown) => deserializeConversation(serializeConversation({
    headId: 'a1',
    messages: [{ parentId: null, message: userMessage('u1', '問題') }, { parentId: 'u1', message: failed(error) }],
  })).messages[1].message.status as { error?: { message: string } }
  assert.equal(reload({ code: 'unknown', message: '伺服器暫時無法回應' }).error?.message, '伺服器暫時無法回應')
  assert.equal(reload({ message: 5 }).error, undefined)
})

test('a cleared conversation can be brought back once', async () => {
  const history = createConversationHistory(fakeStorage())
  assert.equal(await history.restore(), null)
  await history.append({ parentId: null, message: userMessage('u1', '問題') })
  await history.append({ parentId: 'u1', message: assistantMessage('a1', '回答') })
  await history.clear()
  await history.clear() // clearing an empty conversation must not lose the earlier one
  assert.equal(history.hasCleared(), true)
  assert.deepEqual((await history.restore())?.messages.map((item) => item.message.id), ['u1', 'a1'])
  assert.equal(history.hasCleared(), false)
  assert.equal((await history.load()).messages.length, 2)
})

test('full storage drops the undo copy rather than the current conversation', async () => {
  const storage = fakeStorage()
  const history = createConversationHistory(storage)
  await history.append({ parentId: null, message: userMessage('u1', '舊') })
  await history.clear()
  const setItem = storage.setItem.bind(storage)
  storage.setItem = (key: string, value: string) => {
    if (history.hasCleared()) throw new Error('QuotaExceededError')
    setItem(key, value)
  }
  await history.append({ parentId: null, message: userMessage('u2', '新') })
  assert.equal(history.hasCleared(), false)
  assert.deepEqual((await history.load()).messages.map((item) => item.message.id), ['u2'])
})
