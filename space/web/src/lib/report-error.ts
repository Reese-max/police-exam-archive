export type ReportErrorPayload = {
  question: string
  answer: string
  note: string
  question_ids: string[]
}

export function extractQuestionIds(sources: string): string[] {
  return [...new Set(sources.match(/[0-9a-f]{16}/g) ?? [])].slice(0, 20)
}

export function buildReportPayload(
  question: string,
  answer: string,
  sources: string,
  note: string,
): ReportErrorPayload {
  return {
    question: question.slice(0, 500),
    answer: answer.slice(0, 3000),
    note: note.slice(0, 1000),
    question_ids: extractQuestionIds(sources),
  }
}
