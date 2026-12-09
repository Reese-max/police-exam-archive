import assert from 'node:assert/strict'
import { test } from 'node:test'
import { citationId, isPending, linkCitations, padBold, parseSources, prepareAnswer, splitReply } from './gradio.ts'

test('isPending tells a progress line from an answer', () => {
  assert.equal(isPending(''), true)
  assert.equal(isPending('已完成檢索（5 題考題、3 條條文），正在整理回答…'), true)
  assert.equal(isPending('已完成檢索（0 題考題、0 條條文），正在撰寫申論擬答並排版，通常需要 1–2 分鐘…'), true)
  assert.equal(isPending('結論：可以拒絕。[條1]'), false)
  // an answer that happens to mention retrieval is still an answer
  assert.equal(isPending('依本次資料，已完成檢索的條文顯示…'), false)
})

test('splitReply keeps a progress-only assistant message as text', () => {
  assert.deepEqual(
    splitReply([
      { role: 'user', content: '問題' },
      { role: 'assistant', content: '已完成檢索，正在整理回答…' },
    ]),
    { text: '已完成檢索，正在整理回答…', sources: null, wrongAnswers: null, retryQuestionIds: null },
  )
})

test('splitReply separates the answer and current-turn sources', () => {
  assert.deepEqual(
    splitReply([
      { role: 'user', content: '問題' },
      { role: 'assistant', content: '回答第一段' },
      { role: 'assistant', content: '回答第二段' },
      {
        role: 'assistant',
        content: '來源 markdown',
        metadata: { title: '本輪參考來源' },
      },
    ]),
    {
      text: '回答第一段\n\n回答第二段',
      sources: { title: '本輪參考來源', content: '來源 markdown' },
      wrongAnswers: null,
      retryQuestionIds: null,
    },
  )
})

test('splitReply excludes sources belonging to earlier turns', () => {
  assert.deepEqual(
    splitReply([
      { role: 'user', content: '舊問題' },
      {
        role: 'assistant',
        content: '舊來源',
        metadata: { title: '舊來源區塊' },
      },
      { role: 'assistant', content: '舊回答' },
      { role: 'user', content: '新問題' },
      { role: 'assistant', content: '新回答' },
    ]),
    { text: '新回答', sources: null, wrongAnswers: null, retryQuestionIds: null },
  )
})

test('splitReply returns empty text without assistant messages', () => {
  assert.deepEqual(splitReply([{ role: 'user', content: '問題' }]), {
    text: '',
    sources: null,
    wrongAnswers: null,
    retryQuestionIds: null,
  })
})

test('splitReply extracts wrong answer data without showing it as text or sources', () => {
  const question = {
    question_id: '0123456789abcdef',
    year: 115,
    category: '行政警察',
    subject: '警察法規',
    number: 3,
    stem: '題幹',
  }
  assert.deepEqual(
    splitReply([
      { role: 'user', content: '答案' },
      { role: 'assistant', content: '計分報告' },
      {
        role: 'assistant',
        content: JSON.stringify([question]),
        metadata: { title: '錯題資料' },
      },
    ]),
    { text: '計分報告', sources: null, wrongAnswers: [question], retryQuestionIds: null },
  )
})

test('splitReply attaches the structured essay payload to the visible reply', () => {
  const essay = { question: '原題', title: '題目', sections: [{ heading: '一、理由', text: '說明' }] }
  assert.deepEqual(splitReply([
    { role: 'user', content: '擬答：原題' },
    { role: 'assistant', content: '擬答文字' },
    { role: 'assistant', content: JSON.stringify(essay), metadata: { title: '__essay_payload__' } },
  ]), {
    text: '擬答文字', sources: null, wrongAnswers: null, retryQuestionIds: null,
    essay,
  })
})

test('splitReply exposes ids of questions actually present in a retry quiz', () => {
  assert.deepEqual(
    splitReply([
      { role: 'user', content: '再考一次：0123456789abcdef' },
      { role: 'assistant', content: '題目' },
      {
        role: 'assistant',
        content: '["0123456789abcdef"]',
        metadata: { title: '再考題目' },
      },
    ]),
    {
      text: '題目',
      sources: null,
      wrongAnswers: null,
      retryQuestionIds: ['0123456789abcdef'],
    },
  )
})

test('parseSources splits the sources block into cited items', () => {
  const block = [
    '[題1]', '1. Q-1 [choice]', '題幹：甲', '',
    '## 相關現行條文', '', '[條1]', '', '警察職權行使法 第 6 條', '', '條文內容',
    '', '[條2]', '', '刑法 第 1 條',
  ].join('  \n')
  const items = parseSources(block)
  assert.deepEqual(Object.keys(items), ['題1', '條1', '條2'])
  assert.match(items['題1'], /題幹：甲/)
  assert.doesNotMatch(items['題1'], /相關現行條文|警察職權/)
  assert.match(items['條1'], /條文內容/)
  assert.doesNotMatch(items['條1'], /刑法/)
})

test('linkCitations turns citations into source links', () => {
  assert.equal(
    linkCitations('依規定[條2]，答案為[題1](A)。[其他]'),
    '依規定[條2](#src-條2)，答案為[題1](#src-題1)(A)。[其他]',
  )
})

test('padBold pads only bold text that starts or ends with punctuation', () => {
  assert.equal(padBold('重點是**「合理懷疑」如何判斷**，而非'), '重點是\u200A**「合理懷疑」如何判斷**\u200A，而非')
  assert.equal(padBold('**注意：**警察得'), '\u200A**注意：**\u200A警察得')
  for (const text of ['一般**粗體**文字', '2 ** 3 ** 4', '沒有粗體']) assert.equal(padBold(text), text)
  assert.equal(prepareAnswer('**「甲」**[條1]'), '\u200A**「甲」**\u200A[條1](#src-條1)')
})

test('citationId accepts only citation links and never throws', () => {
  assert.equal(citationId('#src-%E6%A2%9D2'), '條2')
  assert.equal(citationId('#src-題1'), '題1')
  assert.equal(citationId('#src-網1'), '網1')
  for (const href of ['#src-%E6', '#src-%ZZ', '#src-x', 'https://example.com', undefined]) {
    assert.equal(citationId(href), '')
  }
})

test('web citations are parsed and linked like exam and law citations', () => {
  assert.deepEqual(parseSources('## 網路搜尋結果（非官方來源）\n\n[網1]\n\n標題'), {
    網1: '\n標題\n',
  })
  assert.equal(linkCitations('參考[網1]。'), '參考[網1](#src-網1)。')
})

test('judgment citations are parsed, linked, and identified', () => {
  assert.deepEqual(parseSources('## 實務見解（法院裁判摘錄）\n\n[判1]\n\n裁判摘錄'), {
    判1: '\n裁判摘錄\n',
  })
  assert.equal(linkCitations('參考[判1]。'), '參考[判1](#src-判1)。')
  assert.equal(citationId('#src-判1'), '判1')
})

test('third-party reference citations are parsed, linked, and identified', () => {
  assert.deepEqual(parseSources(
    '## 參考資料（小飛象免費題庫）\n\n[參1]\n\n科目：數位鑑識\n主題：數位證據保全',
  ), {
    參1: '\n科目：數位鑑識\n主題：數位證據保全\n',
  })
  assert.equal(linkCitations('依參考資料整理[參1]。'), '依參考資料整理[參1](#src-參1)。')
  assert.equal(citationId('#src-參1'), '參1')
})
