import type { ThreadMessage } from '@assistant-ui/react'
import { isTransientProgress } from './conversation-history.ts'

const textOf = (message: ThreadMessage) =>
  message.content
    .filter((part) => part.type === 'text')
    .map((part) => part.text)
    .join('\n\n')
    .trim()

const sourcesOf = (message: ThreadMessage) =>
  message.content
    .filter((part) => part.type === 'reasoning')
    .map((part) => part.text)
    .join('\n\n')
    .trim()

// One section per turn: user question, assistant answer, that turn's sources.
export const conversationToMarkdown = (
  messages: readonly ThreadMessage[],
): string => {
  const lines: string[] = ['# 警察考古題 AI 助理對話']
  let round = 0
  let inRound = false
  for (const message of messages) {
    if (message.role === 'user') {
      round += 1
      inRound = true
      lines.push('', `## 第 ${round} 輪`, '', '### 問題', '', textOf(message))
    } else if (message.role === 'assistant') {
      if (message.status?.type === 'running') continue
      if (!inRound) {
        round += 1
        inRound = true
        lines.push('', `## 第 ${round} 輪`)
      }
      const answer = isTransientProgress(message)
        ? '（已停止產生回答）'
        : textOf(message)
      lines.push('', '### 回答', '', answer)
      const sources = sourcesOf(message)
      if (sources) lines.push('', '### 本輪參考來源', '', sources)
    }
  }
  return `${lines.join('\n')}\n`
}

const pad = (n: number) => String(n).padStart(2, '0')

// 警察考古題對話-YYYYMMDD-HHmm.md, in local time.
export const exportFilename = (date: Date) =>
  `警察考古題對話-${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}-${pad(date.getHours())}${pad(date.getMinutes())}.md`
