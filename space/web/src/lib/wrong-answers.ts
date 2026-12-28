export type WrongAnswer = {
  question_id: string
  year: number | null
  category: string
  subject: string
  number: number | string | null
  stem: string
  laws?: string[]
  stage?: number // how many reviews in a row were right
  due?: number // when to review it next; absent for questions saved before reviews were scheduled
}

export const WRONG_ANSWERS_STORAGE_KEY = 'police-exam-archive.wrong-answers.v1'
export const REVIEW_DAYS = [1, 3, 7, 21]
const MAX_WRONG_ANSWERS = 500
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
    typeof item.stem === 'string' &&
    (item.laws === undefined ||
      (Array.isArray(item.laws) && item.laws.every((law) => typeof law === 'string'))) &&
    (item.stage === undefined || Number.isInteger(item.stage)) &&
    (item.due === undefined || Number.isFinite(item.due))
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

export const readWrongAnswers = (value: string | null): WrongAnswer[] =>
  parseWrongAnswerData(value).slice(-MAX_WRONG_ANSWERS)

export const writeWrongAnswers = (answers: WrongAnswer[]) =>
  JSON.stringify(answers.filter(isWrongAnswer).slice(-MAX_WRONG_ANSWERS))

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
  return [...byId.values()].slice(-MAX_WRONG_ANSWERS)
}

// By calendar day: a question missed at 22:00 is due the next morning, not the next night.
const dayAfter = (now: Date, days: number) =>
  new Date(now.getFullYear(), now.getMonth(), now.getDate() + days).getTime()

export const isDue = (answer: WrongAnswer, now: Date) =>
  answer.due === undefined || answer.due <= now.getTime()

// Wrong again starts over; right moves on to the next interval, and after the last one the question leaves the book.
// Right before it is due changes nothing: cramming the same day says little about remembering it.
export const recordQuiz = (
  current: WrongAnswer[],
  wrong: WrongAnswer[],
  retriedIds: string[],
  now: Date,
): WrongAnswer[] => {
  const wrongIds = new Set(wrong.map((answer) => answer.question_id))
  const rightIds = new Set(retriedIds.filter((id) => !wrongIds.has(id)))
  const kept = current.flatMap((answer) => {
    if (!rightIds.has(answer.question_id) || !isDue(answer, now)) return [answer]
    const stage = (answer.stage ?? 0) + 1
    return stage < REVIEW_DAYS.length ? [{ ...answer, stage, due: dayAfter(now, REVIEW_DAYS[stage]) }] : []
  })
  return mergeWrongAnswers(
    kept,
    wrong.map((answer) => ({ ...answer, stage: 0, due: dayAfter(now, REVIEW_DAYS[0]) })),
  )
}

// Most missed first; a question tied to no statute counts under its subject, without the list of laws in brackets.
export const weakTopics = (answers: WrongAnswer[]) => {
  const topics = new Map<string, string[]>()
  for (const answer of answers) {
    const names = answer.laws?.length ? answer.laws : [answer.subject.split(/[(（]/)[0].trim() || '其他']
    for (const name of new Set(names)) topics.set(name, [...(topics.get(name) ?? []), answer.question_id])
  }
  return [...topics].map(([name, ids]) => ({ name, ids })).sort((a, b) => b.ids.length - a.ids.length)
}

// The ids a review asked for that the question bank no longer has: a repaired question gets a new id, and the old
// one could never be answered, so it would stay due for good. `found` is null when the reply did not say.
export const goneQuestionIds = (question: string, found: string[] | null) =>
  found && question.startsWith('再考一次：')
    ? (question.match(/[0-9a-f]{16}/g) ?? []).filter((id) => !found.includes(id))
    : []

export const removeWrongAnswer = (answers: WrongAnswer[], questionId: string) =>
  answers.filter((answer) => answer.question_id !== questionId)
