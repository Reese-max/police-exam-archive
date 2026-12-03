import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  mergeWrongAnswers,
  parseWrongAnswerData,
  readWrongAnswers,
  removeWrongAnswer,
  removeWrongAnswers,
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

test('merge deduplicates by question id, moves updates to newest, and keeps 200', () => {
  const merged = mergeWrongAnswers(
    [item('0123456789abcdef', 'old'), item('1111111111111111')],
    [item('0123456789abcdef', 'updated')],
  )
  assert.deepEqual(merged, [item('1111111111111111'), item('0123456789abcdef', 'updated')])
  assert.equal(mergeWrongAnswers([], Array.from({ length: 205 }, (_, i) =>
    item(i.toString(16).padStart(16, '0')),
  )).length, 200)
})

test('remove helpers remove one id or a set of ids', () => {
  const answers = [item('0123456789abcdef'), item('1111111111111111')]
  assert.deepEqual(removeWrongAnswer(answers, answers[0].question_id), [answers[1]])
  assert.deepEqual(removeWrongAnswers(answers, [answers[1].question_id]), [answers[0]])
})
