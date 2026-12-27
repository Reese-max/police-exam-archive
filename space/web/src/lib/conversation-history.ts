import type {
  ExportedMessageRepository,
  ExportedMessageRepositoryItem,
  RunConfig,
  ThreadHistoryAdapter,
  ThreadMessage,
} from '@assistant-ui/react'
import { isPending } from '../gradio.ts'

export const CONVERSATION_STORAGE_KEY =
  'police-exam-archive.conversation.v1'

export type KeyValueStorage = {
  getItem(key: string): string | null
  setItem(key: string, value: string): void
  removeItem(key: string): void
}

/** A server job answering a user message; `saved`: its wrong answers are already in 錯題本. */
export type AnswerJob = { id: string; startedAt: number; saved?: boolean }

export type ConversationHistory = ThreadHistoryAdapter & {
  clear(): Promise<void>
  /** Brings back the conversation the last clear() removed; null when there is none. */
  restore(): Promise<ExportedMessageRepository | null>
  hasCleared(): boolean
  /** Remembers (or, with null, forgets) the server job answering a user message. */
  setJob(messageId: string, job: AnswerJob | null): void
  getJob(messageId: string): AnswerJob | null
  hasAnswer(messageId: string): boolean
}

const EMPTY_REPOSITORY: ExportedMessageRepository = {
  headId: null,
  messages: [],
}

const getText = (message: ThreadMessage) =>
  message.content
    .filter((part) => part.type === 'text')
    .map((part) => part.text)
    .join('')

// A cancelled run that only produced the retrieval progress line has no answer worth keeping.
export const isTransientProgress = (message: ThreadMessage) =>
  message.role === 'assistant' &&
  message.status?.type === 'incomplete' &&
  message.status.reason === 'cancelled' &&
  isPending(getText(message))

const isPersistable = (message: ThreadMessage) =>
  message.role !== 'assistant' ||
  (message.status?.type !== 'running' &&
    message.status?.type !== 'requires-action')

export const upsertConversationItem = (
  repository: ExportedMessageRepository,
  item: ExportedMessageRepositoryItem,
  advanceHead: boolean,
): ExportedMessageRepository => {
  const id = item.message.id
  if (!isPersistable(item.message)) {
    return deleteConversationItems(repository, new Set([id]), item.parentId)
  }
  const stored: ExportedMessageRepositoryItem = {
    parentId: item.parentId,
    message: item.message,
    ...(item.runConfig !== undefined && { runConfig: item.runConfig }),
  }
  const index = repository.messages.findIndex(
    (existing) => existing.message.id === id,
  )
  const messages =
    index < 0
      ? [...repository.messages, stored]
      : repository.messages.map((existing, i) => (i === index ? stored : existing))
  return {
    headId: advanceHead ? id : (repository.headId ?? id),
    messages,
  }
}

export const deleteConversationItems = (
  repository: ExportedMessageRepository,
  ids: ReadonlySet<string>,
  preferredHeadId?: string | null,
): ExportedMessageRepository => {
  let messages = repository.messages.filter(
    (item) => !ids.has(item.message.id),
  )
  // Drop messages whose parent was removed; repeat until no orphan is left.
  let again = true
  while (again) {
    const kept = new Set(messages.map((item) => item.message.id))
    const next = messages.filter(
      (item) => item.parentId === null || kept.has(item.parentId),
    )
    again = next.length !== messages.length
    messages = next
  }

  let headId: string | null = repository.headId ?? null
  if (
    (headId == null ||
      !messages.some((item) => item.message.id === headId)) &&
    messages.length > 0
  ) {
    headId = null
    if (
      preferredHeadId != null &&
      messages.some((item) => item.message.id === preferredHeadId)
    ) {
      headId = preferredHeadId
    } else {
      // Same fallback as the runtime's importer: the last leaf in order.
      const parents = new Set(
        messages
          .map((item) => item.parentId)
          .filter((id): id is string => id != null),
      )
      for (const item of messages) {
        if (!parents.has(item.message.id)) headId = item.message.id
      }
    }
  }
  return { headId, messages }
}

export const serializeConversation = (
  repository: ExportedMessageRepository,
): string =>
  JSON.stringify({
    v: 1,
    headId: repository.headId ?? null,
    messages: repository.messages,
  })

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value)

const isRole = (value: unknown): value is ThreadMessage['role'] =>
  value === 'user' || value === 'assistant' || value === 'system'

const parseStoredDate = (value: unknown): Date | null => {
  if (value instanceof Date && !Number.isNaN(value.getTime())) return value
  if (typeof value !== 'string' && typeof value !== 'number') return null
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? null : date
}

const parseStatus = (
  value: unknown,
): ThreadMessage['status'] | undefined => {
  if (!isRecord(value)) return { type: 'complete', reason: 'unknown' }
  const { type, reason } = value as { type?: unknown; reason?: unknown }
  if (
    (type === 'complete' || type === 'incomplete') &&
    typeof reason === 'string'
  ) {
    // the error text is what the reader sees: without it a reload shows a bare fallback
    const error = isRecord(value.error) && typeof value.error.message === 'string'
      ? { error: { code: 'unknown', message: value.error.message } }
      : undefined
    return { type, reason, ...error } as ThreadMessage['status']
  }
  return { type: 'complete', reason: 'unknown' }
}

const parseStoredMessage = (value: unknown): ThreadMessage | null => {
  if (!isRecord(value) || typeof value.id !== 'string') return null
  if (!isRole(value.role) || !Array.isArray(value.content)) return null
  const createdAt = parseStoredDate(value.createdAt)
  if (!createdAt) return null
  if (!isRecord(value.metadata) || !isRecord(value.metadata.custom)) return null
  const content = value.content.filter(
    (part) => isRecord(part) && typeof part.type === 'string',
  )
  const message = {
    ...value,
    createdAt,
    content,
    ...(value.role === 'assistant' && { status: parseStatus(value.status) }),
  } as unknown as ThreadMessage
  return isPersistable(message) ? message : null
}

const parseStoredItem = (
  value: unknown,
): ExportedMessageRepositoryItem | null => {
  if (!isRecord(value)) return null
  if (value.parentId !== null && typeof value.parentId !== 'string') return null
  const message = parseStoredMessage(value.message)
  if (!message) return null
  return {
    parentId: value.parentId as string | null,
    message,
    ...(isRecord(value.runConfig) && {
      runConfig: value.runConfig as RunConfig,
    }),
  }
}

// Always returns a usable repository: broken or foreign content becomes an
// empty conversation instead of an exception the page would have to handle.
export const deserializeConversation = (
  raw: string | null,
): ExportedMessageRepository => {
  if (!raw) return EMPTY_REPOSITORY
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch {
    return EMPTY_REPOSITORY
  }
  if (!isRecord(parsed) || !Array.isArray(parsed.messages)) {
    return EMPTY_REPOSITORY
  }

  const messages: ExportedMessageRepositoryItem[] = []
  const seen = new Set<string>()
  for (const value of parsed.messages) {
    const item = parseStoredItem(value)
    if (!item || seen.has(item.message.id)) continue
    seen.add(item.message.id)
    messages.push(item)
  }

  return deleteConversationItems(
    { headId: typeof parsed.headId === 'string' ? parsed.headId : null, messages },
    new Set(),
  )
}

export function createConversationHistory(
  storage: KeyValueStorage,
  key = CONVERSATION_STORAGE_KEY,
): ConversationHistory {
  // Serialize mutations so an append racing a clear keeps a defined order.
  let queue: Promise<void> = Promise.resolve()
  const enqueue = (op: () => void): Promise<void> => {
    queue = queue.then(op, op)
    return queue
  }
  const clearedKey = `${key}.cleared`
  const getJob = (messageId: string): AnswerJob | null => {
    try {
      return JSON.parse(storage.getItem(`${key}.job.${messageId}`) ?? 'null') as AnswerJob | null
    } catch {
      return null // unreadable: the conversation itself must still load
    }
  }
  const read = () => deserializeConversation(storage.getItem(key))
  const write = (
    fn: (repo: ExportedMessageRepository) => ExportedMessageRepository,
  ) =>
    enqueue(() => {
      const next = serializeConversation(fn(read()))
      try {
        storage.setItem(key, next)
      } catch (error) {
        // full: the conversation in use matters more than the copy kept for undo
        if (storage.getItem(clearedKey) === null) throw error
        storage.removeItem(clearedKey)
        storage.setItem(key, next)
      }
    })

  return {
    // localStorage must never break the page: every failure becomes a no-op.
    load: () =>
      queue.then(
        () => {
          try {
            const repo = read()
            // the unanswered question is the head, or the head's parent while 重新生成 runs or after an error
            const head = repo.messages.find((item) => item.message.id === repo.headId)
            const waiting = [head?.message.id, head?.parentId].find((id) => id && getJob(id))
            return waiting ? { ...repo, headId: waiting, unstable_resume: true } : repo
          } catch {
            return EMPTY_REPOSITORY
          }
        },
        () => EMPTY_REPOSITORY,
      ),
    append: (item) => write((repo) => upsertConversationItem(repo, item, true)),
    update: (item) => write((repo) => upsertConversationItem(repo, item, false)),
    delete: (items) =>
      write((repo) =>
        deleteConversationItems(
          repo,
          new Set(items.map((item) => item.message.id)),
        ),
      ),
    clear: () =>
      enqueue(() => {
        try {
          // an empty conversation must not replace the one that can still be brought back
          const raw = storage.getItem(key)
          storage.removeItem(key)
          if (raw && deserializeConversation(raw).messages.length) storage.setItem(clearedKey, raw)
        } catch {
          /* storage disabled or unreadable: keep the page working */
        }
      }),
    restore: async () => {
      await queue.catch(() => undefined)
      const raw = storage.getItem(clearedKey)
      if (!raw) return null
      storage.removeItem(clearedKey)
      storage.setItem(key, raw)
      return read()
    },
    hasCleared: () => storage.getItem(clearedKey) !== null,
    hasAnswer: (messageId) => {
      try {
        return read().messages.some((item) => item.parentId === messageId && item.message.role === 'assistant')
      } catch {
        return false
      }
    },
    getJob,
    setJob: (messageId, job) => {
      try {
        if (job) storage.setItem(`${key}.job.${messageId}`, JSON.stringify(job))
        else storage.removeItem(`${key}.job.${messageId}`)
      } catch {
        /* storage full or disabled: only recovery after a reload is lost */
      }
    },
  }
}
