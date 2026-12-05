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

test('upsert skips a progress-only cancelled assistant message', () => {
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
    ['u1'],
  )
  assert.equal(repository.headId, 'u1')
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

test('history adapter does not write a progress line', async () => {
  const storage = fakeStorage()
  const history = createConversationHistory(storage)
  await history.append({ parentId: null, message: userMessage('u1', '問題') })
  await history.append({ parentId: 'u1', message: cancelledProgress('a1') })
  const repository = await history.load()
  assert.deepEqual(
    repository.messages.map((item) => item.message.id),
    ['u1'],
  )
})
