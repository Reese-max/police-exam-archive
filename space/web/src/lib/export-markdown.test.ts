import assert from 'node:assert/strict'
import { test } from 'node:test'
import type { ThreadMessage } from '@assistant-ui/react'
import {
  conversationToMarkdown,
  exportFilename,
} from './export-markdown.ts'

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

test('conversationToMarkdown exports turns with answers and sources', () => {
  const markdown = conversationToMarkdown([
    userMessage('u1', '警察何時可以查證身分？'),
    assistantMessage('a1', '依《警察職權行使法》第 6 條…', {
      content: [
        { type: 'text', text: '依《警察職權行使法》第 6 條…' },
        {
          type: 'reasoning',
          text: '## 相關現行條文\n\n[條1]\n\n[警察職權行使法](https://example.com/law)',
        },
      ],
    }),
    userMessage('u2', '追問細節'),
    assistantMessage('a2', '第二輪回答', {
      status: { type: 'incomplete', reason: 'other' },
    }),
  ])
  assert.match(markdown, /^# 警察考古題 AI 助理對話/)
  assert.match(markdown, /## 第 1 輪/)
  assert.match(markdown, /### 問題\n\n警察何時可以查證身分？/)
  assert.match(markdown, /### 回答\n\n依《警察職權行使法》第 6 條…/)
  assert.match(markdown, /### 本輪參考來源\n\n## 相關現行條文\n\n\[條1\]\n\n\[警察職權行使法\]\(https:\/\/example\.com\/law\)/)
  assert.match(markdown, /## 第 2 輪/)
  assert.match(markdown, /第二輪回答/)
  assert.equal(markdown.endsWith('\n'), true)
})

test('conversationToMarkdown handles an empty conversation', () => {
  assert.equal(conversationToMarkdown([]), '# 警察考古題 AI 助理對話\n')
})

test('conversationToMarkdown skips a running message and marks a stopped one', () => {
  const markdown = conversationToMarkdown([
    userMessage('u1', '問題'),
    assistantMessage('a1', '寫到一半', { status: { type: 'running' } }),
    userMessage('u2', '問題二'),
    assistantMessage('a2', '已完成檢索（2 題考題、1 條條文），正在整理回答…', {
      status: { type: 'incomplete', reason: 'cancelled' },
    }),
  ])
  assert.doesNotMatch(markdown, /寫到一半|已完成檢索/)
  assert.match(markdown, /（已停止產生回答）/)
})

test('conversationToMarkdown keeps a cancelled answer that has real text', () => {
  const markdown = conversationToMarkdown([
    userMessage('u1', '問題'),
    assistantMessage('a1', '部分回答的內容', {
      status: { type: 'incomplete', reason: 'cancelled' },
    }),
  ])
  assert.match(markdown, /部分回答的內容/)
})

test('exportFilename uses the 對話-YYYYMMDD-HHmm.md pattern in local time', () => {
  assert.equal(
    exportFilename(new Date(2026, 11, 3, 21, 5)),
    '警察考古題對話-20261203-2105.md',
  )
  assert.equal(
    exportFilename(new Date(2026, 0, 9, 8, 30)),
    '警察考古題對話-20260109-0830.md',
  )
})
