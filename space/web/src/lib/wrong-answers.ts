export type WrongAnswer = {
  question_id: string
  year: number | null
  category: string
  subject: string
  number: number | string | null
  stem: string
}

export const WRONG_ANSWERS_STORAGE_KEY = 'police-exam-archive.wrong-answers.v1'
const QUESTION_ID = /^[0-9a-f]{16}$/

const isWrongAnswer = (value: unknown): value is WrongAnswer => {
  if (!value || typeof value !== 'object') return false
  const item = value as Partial<WrongAnswer>
  return (
    typeof item.question_id === 'string' &&
    QUESTION_ID.test(item.question_id) &&
    (typeof item.year === 'number' || item.year === null) &&
    typeof item.category === 'string' &&
    typeof item.subject === 'string' &&
    (typeof item.number === 'number' || typeof item.number === 'string' || item.number === null) &&
    typeof item.stem === 'string'
  )
}

export const parseWrongAnswerData = (value: unknown): WrongAnswer[] => {
  if (typeof value !== 'string') return []
  try {
    const parsed: unknown = JSON.parse(value)
    return Array.isArray(parsed) ? parsed.filter(isWrongAnswer) : []
  } catch {
    return []
  }
}

export const readWrongAnswers = (value: string | null): WrongAnswer[] => {
  if (!value) return []
  try {
    const parsed: unknown = JSON.parse(value)
    return Array.isArray(parsed) ? parsed.filter(isWrongAnswer).slice(-200) : []
  } catch {
    return []
  }
}

export const writeWrongAnswers = (answers: WrongAnswer[]) =>
  JSON.stringify(answers.filter(isWrongAnswer).slice(-200))

export const mergeWrongAnswers = (
  current: WrongAnswer[],
  incoming: WrongAnswer[],
) => {
  const byId = new Map<string, WrongAnswer>()
  for (const answer of [...current, ...incoming]) {
    if (!isWrongAnswer(answer)) continue
    byId.delete(answer.question_id)
    byId.set(answer.question_id, answer)
  }
  return [...byId.values()].slice(-200)
}

export const removeWrongAnswer = (answers: WrongAnswer[], questionId: string) =>
  answers.filter((answer) => answer.question_id !== questionId)

export const removeWrongAnswers = (answers: WrongAnswer[], questionIds: string[]) => {
  const ids = new Set(questionIds)
  return answers.filter((answer) => !ids.has(answer.question_id))
}
