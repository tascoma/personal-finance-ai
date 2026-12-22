import { get, post, del, streamPost, ApiError } from './client'

/** The backend's limit on one message. */
export const MAX_MESSAGE_LENGTH = 20_000

/** A change the assistant wants to make. Nothing is written until the user approves it. */
export interface ProposedChange {
  id: string
  title: string
  /** Why, in the assistant's words. */
  reason: string | null
  fields: { label: string; value: string }[]
  /** `failed`: approved, but it could no longer be done, so nothing was written. */
  status: 'pending' | 'approved' | 'denied' | 'failed'
}

export interface ChatMessage {
  id: string
  role: 'user' | 'assistant'
  content: string
  changes: ProposedChange[] | null
  created_at: string
}

export interface ChatSession {
  id: string
  title: string | null
  created_at: string
  updated_at: string
}

export interface ChatSessionDetail {
  session: ChatSession
  messages: ChatMessage[]
}

/** The saved turn, sent once the reply is finished. */
export interface ChatTurn {
  /** Null when the turn answers a proposed change. */
  user: ChatMessage | null
  /** The earlier message whose changes this turn decided, with their new statuses. */
  decided: ChatMessage | null
  assistant: ChatMessage
  title: string | null
}

// The `delta`, `tool`, `done` and `error` events. Each has its own fields, so they tell themselves apart.
type ChatEvent = { text: string } | { tool: string } | ChatTurn | { detail: string }

export function listChats(): Promise<ChatSession[]> {
  return get<ChatSession[]>('/chat/sessions')
}

export function getChat(id: string): Promise<ChatSessionDetail> {
  return get<ChatSessionDetail>(`/chat/sessions/${id}`)
}

export function createChat(): Promise<ChatSession> {
  return post<ChatSession>('/chat/sessions')
}

export function deleteChat(id: string): Promise<void> {
  return del<void>(`/chat/sessions/${id}`)
}

/**
 * Sends a message. `onDelta` gets each piece of the reply as it streams, and `onTool` the name of
 * each lookup the assistant makes. `periodId` is the month whose page the user is on. The promise
 * resolves with the saved turn, or rejects if the turn failed, in which case nothing was saved.
 */
export function sendChatMessage(
  id: string,
  content: string,
  periodId: string | null,
  onDelta: (text: string) => void,
  onTool: (name: string) => void,
): Promise<ChatTurn> {
  return streamTurn(`/chat/sessions/${id}/messages`, { content, period_id: periodId }, onDelta, onTool)
}

/**
 * Approves (true) or denies (false) every change that is waiting, by its id, and streams the
 * assistant's next turn like `sendChatMessage`. If the turn fails, the changes are still waiting.
 */
export function decideChanges(
  id: string,
  decisions: Record<string, boolean>,
  periodId: string | null,
  onDelta: (text: string) => void,
  onTool: (name: string) => void,
): Promise<ChatTurn> {
  return streamTurn(`/chat/sessions/${id}/decisions`, { decisions, period_id: periodId }, onDelta, onTool)
}

async function streamTurn(
  path: string,
  body: object,
  onDelta: (text: string) => void,
  onTool: (name: string) => void,
): Promise<ChatTurn> {
  // So "today" and "last month" are the user's: the server's clock is UTC.
  const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone
  for await (const event of streamPost<ChatEvent>(path, { ...body, timezone })) {
    if ('text' in event) onDelta(event.text)
    else if ('tool' in event) onTool(event.tool)
    else if ('detail' in event) throw new ApiError(500, event.detail)
    else return event
  }
  throw new ApiError(500, 'The reply stopped before it finished. Please try again.')
}
