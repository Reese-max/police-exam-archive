import assert from 'node:assert/strict'
import { test } from 'node:test'
import { hasSavedEssay, parseSavedEssay } from './essay.ts'

test('saved essay payload keeps only the question, title, and section text', () => {
  const input = { question: '原題', title: '題目', sections: [{ heading: '一、理由', text: '說明' }] }
  assert.deepEqual(parseSavedEssay(input), input)
  assert.equal(hasSavedEssay(input), true)
  assert.equal(hasSavedEssay({ ...input, downloadUrl: 'https://files.example/token' }), false)
  assert.equal(hasSavedEssay({ ...input, sections: [{ ...input.sections[0], id: 'service-id' }] }), false)
})
