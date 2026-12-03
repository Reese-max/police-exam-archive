import assert from 'node:assert/strict'
import test from 'node:test'
import { buildReportPayload, extractQuestionIds } from './report-error.ts'

test('extracts unique lowercase question ids with a twenty id limit', () => {
  const ids = Array.from({ length: 21 }, (_, index) => index.toString(16).padStart(16, '0'))
  assert.deepEqual(extractQuestionIds(`[${ids[0]}] ${ids.join(' ')} ${ids[0].toUpperCase()}`), ids.slice(0, 20))
})

test('builds a bounded report payload from the current turn', () => {
  const payload = buildReportPayload('q'.repeat(501), 'a'.repeat(3001), 'id: 0123456789abcdef', 'n'.repeat(1001))
  assert.equal(payload.question.length, 500)
  assert.equal(payload.answer.length, 3000)
  assert.equal(payload.note.length, 1000)
  assert.deepEqual(payload.question_ids, ['0123456789abcdef'])
})
