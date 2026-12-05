export type SavedEssay = {
  question: string
  title: string
  sections: { heading: string; text: string }[]
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value)

export const parseSavedEssay = (value: unknown): SavedEssay | null => {
  if (!isRecord(value) || Object.keys(value).some((key) => !['question', 'title', 'sections'].includes(key))) return null
  if (typeof value.question !== 'string' || !value.question.trim() || value.question.length > 2000) return null
  if (typeof value.title !== 'string' || !value.title.trim() || value.title.length > 100) return null
  if (!Array.isArray(value.sections) || value.sections.length < 1 || value.sections.length > 8) return null
  const sections: SavedEssay['sections'] = []
  let total = 0
  for (const section of value.sections) {
    if (!isRecord(section) || Object.keys(section).some((key) => key !== 'heading' && key !== 'text')) return null
    if (typeof section.heading !== 'string' || section.heading.length > 60) return null
    if (typeof section.text !== 'string' || !section.text.trim() || section.text.length > 3000) return null
    total += section.heading.length + section.text.length
    sections.push({ heading: section.heading, text: section.text })
  }
  return total <= 12000 ? { question: value.question, title: value.title, sections } : null
}

export const hasSavedEssay = (value: unknown): value is SavedEssay =>
  parseSavedEssay(value) !== null

export type EssayExport = {
  ok: boolean
  message?: string
  files: { format: 'pdf' | 'docx'; url: string }[]
}
