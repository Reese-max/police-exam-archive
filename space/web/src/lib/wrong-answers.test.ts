import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  mergeWrongAnswers,
  parseWrongAnswerData,
  readWrongAnswers,
  goneQuestionIds,
  recordQuiz,
  removeWrongAnswer,
  weakTopics,
  isDue,
  writeWrongAnswers,
  type WrongAnswer,
} from './wrong-answers.ts'

const item = (id: string, stem = id): WrongAnswer => ({
  question_id: id,
  year: 115,
  category: '行政警察',
  subject: '警察法規',
  number: 1,
  stem,
})

test('wrong answer serialization, parsing, and validation', () => {
  const encoded = writeWrongAnswers([item('0123456789abcdef')])
  assert.deepEqual(readWrongAnswers(encoded), [item('0123456789abcdef')])
  assert.deepEqual(parseWrongAnswerData(encoded), [item('0123456789abcdef')])
  assert.deepEqual(parseWrongAnswerData('invalid'), [])
  assert.deepEqual(parseWrongAnswerData('[{"question_id":"bad"}]'), [])
})

test('merge deduplicates by question id, moves updates to newest, and keeps 500', () => {
  const merged = mergeWrongAnswers(
    [item('0123456789abcdef', 'old'), item('1111111111111111')],
    [item('0123456789abcdef', 'updated')],
  )
  assert.deepEqual(merged, [item('1111111111111111'), item('0123456789abcdef', 'updated')])
  assert.equal(mergeWrongAnswers([], Array.from({ length: 505 }, (_, i) =>
    item(i.toString(16).padStart(16, '0')),
  )).length, 500)
})

test('remove drops one id', () => {
  const answers = [item('0123456789abcdef'), item('1111111111111111')]
  assert.deepEqual(removeWrongAnswer(answers, answers[0].question_id), [answers[1]])
})

test('a review moves on at 1, 3, 7 and 21 days, then leaves the book', () => {
  const id = '0123456789abcdef'
  const day = (n: number, hour = 8) => new Date(2026, 11, 28 + n, hour)
  let book = recordQuiz([], [item(id)], [], day(0, 22))
  assert.equal(isDue(book[0], day(0, 23)), false)
  assert.equal(isDue(book[0], day(1, 6)), true) // the next morning, though under 24 hours later
  book = recordQuiz(book, [], [id], day(0, 23)) // right again the same night: not counted
  assert.deepEqual([book[0].stage, book[0].due], [0, day(1, 0).getTime()])
  let today = 1
  for (const days of [3, 7, 21]) {
    book = recordQuiz(book, [], [id], day(today))
    today += days
    assert.equal(book[0].due, day(today, 0).getTime())
  }
  assert.deepEqual(recordQuiz(book, [], [id], day(today)), [])
  const again = recordQuiz(book, [item(id)], [id], day(today))
  assert.deepEqual([again.length, again[0].stage, again[0].due], [1, 0, day(today + 1, 0).getTime()])
})

test('questions saved before scheduling are due now and survive a round trip', () => {
  const old = item('0123456789abcdef')
  assert.equal(isDue(old, new Date()), true)
  const [next] = recordQuiz([old], [], [old.question_id], new Date(2026, 11, 28))
  assert.equal(next.stage, 1)
  assert.deepEqual(readWrongAnswers(writeWrongAnswers([next])), [next])
})

test('weak topics count each statute, or the subject when there is none', () => {
  const answers = [
    { ...item('0000000000000001'), laws: ['刑法'] },
    { ...item('0000000000000002'), laws: ['刑法', '刑事訴訟法'] },
    { ...item('0000000000000003'), laws: [], subject: '警察法規(包括警察法、行政執行法)' },
  ]
  assert.deepEqual(weakTopics(answers).map((topic) => [topic.name, topic.ids.length]), [
    ['刑法', 2], ['刑事訴訟法', 1], ['警察法規', 1],
  ])
})

test('only ids the question bank says it lacks are gone', () => {
  const [a, b] = ['0123456789abcdef', '1111111111111111']
  assert.deepEqual(goneQuestionIds(`再考一次：${a},${b}`, [a]), [b])
  assert.deepEqual(goneQuestionIds(`再考一次：${a},${b}`, null), [])
  assert.deepEqual(goneQuestionIds(`${a} 是什麼`, []), [])
})
