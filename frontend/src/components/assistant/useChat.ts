import { useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { createChat, decideChanges, deleteChat, getChat, sendChatMessage, type ChatMessage, type ChatTurn } from '../../api/chat'

export const CHATS_KEY = ['chats']

const PENDING_USER = 'pending-user'
const PENDING_REPLY = 'pending-reply'

const pending = (id: string, role: ChatMessage['role'], content: string): ChatMessage => ({
  id,
  role,
  content,
  changes: null,
  created_at: new Date().toISOString(),
})

const withoutPending = (messages: ChatMessage[]) =>
  messages.filter((m) => m.id !== PENDING_USER && m.id !== PENDING_REPLY)

const errorMessage = (err: unknown) => (err instanceof Error ? err.message : 'Something went wrong')

/** The open chat: its messages, the draft, and sending, opening and deleting. */
export function useChat(periodId: string | null) {
  const queryClient = useQueryClient()
  const [chatId, setChatId] = useState<string | null>(null)
  const [title, setTitle] = useState<string | null>(null)
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [draft, setDraft] = useState('')
  const [loading, setLoading] = useState(false)
  const [sending, setSending] = useState(false)
  // The lookup in progress, by tool name.
  const [tool, setTool] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  // The chat last asked for, so a slow load can't overwrite a newer one.
  const requestedId = useRef<string | null>(null)

  const refreshChats = () => queryClient.invalidateQueries({ queryKey: CHATS_KEY })

  /** The chat itself is created on the first send, so empty chats never reach the database. */
  function newChat() {
    requestedId.current = null
    setChatId(null)
    setTitle(null)
    setMessages([])
    setError(null)
    setLoading(false)
  }

  async function openChat(id: string) {
    newChat()
    requestedId.current = id
    setChatId(id)
    setLoading(true)
    try {
      const detail = await getChat(id)
      if (requestedId.current !== id) return
      setTitle(detail.session.title)
      setMessages(detail.messages)
      setLoading(false)
    } catch (err) {
      if (requestedId.current !== id) return
      newChat()
      setError(errorMessage(err))
    }
  }

  async function removeChat(id: string) {
    try {
      await deleteChat(id)
      if (id === chatId) newChat()
    } catch (err) {
      setError(errorMessage(err))
    }
    void refreshChats()
  }

  async function send() {
    const content = draft.trim()
    if (!content || sending || loading) return
    setMessages((prev) => [...prev, pending(PENDING_USER, 'user', content)])
    setDraft('')
    const sent = await runTurn(async () => {
      let id = chatId
      if (id === null) {
        id = (await createChat()).id
        setChatId(id)
      }
      return sendChatMessage(id, content, periodId, onDelta, setTool)
    })
    if (!sent) setDraft((current) => current || content)
  }

  /** Answers every change that is waiting. */
  async function decide(decisions: Record<string, boolean>) {
    if (chatId === null || sending) return
    await runTurn(() => decideChanges(chatId, decisions, periodId, onDelta, setTool))
  }

  function onDelta(text: string) {
    setTool(null)
    setMessages((prev) =>
      prev[prev.length - 1]?.id === PENDING_REPLY
        ? prev.map((m) => (m.id === PENDING_REPLY ? { ...m, content: m.content + text } : m))
        : [...prev, pending(PENDING_REPLY, 'assistant', text)],
    )
  }

  /** Streams one turn into the messages. False if it failed. */
  async function runTurn(start: () => Promise<ChatTurn>): Promise<boolean> {
    setError(null)
    setSending(true)
    try {
      const { user, assistant, decided, title } = await start()
      setMessages((prev) => [
        ...withoutPending(prev).map((m) => (m.id === decided?.id ? decided : m)),
        ...(user ? [user] : []),
        assistant,
      ])
      setTitle(title)
      // An approved change can be on the page behind the panel.
      if (decided?.changes?.some((c) => c.status === 'approved')) {
        void queryClient.invalidateQueries({ queryKey: ['accounts'] })
      }
      return true
    } catch (err) {
      // The server saves nothing for a failed turn, so take it back out.
      setMessages(withoutPending)
      setError(errorMessage(err))
      return false
    } finally {
      setSending(false)
      setTool(null)
      void refreshChats()
    }
  }

  return {
    chatId, title, messages, draft, loading, sending, tool, error,
    /** Sent, and the next piece of text isn't here yet: nothing at all, or a lookup is running. */
    waiting: sending && (tool !== null || messages[messages.length - 1]?.id !== PENDING_REPLY),
    setDraft, newChat, openChat, removeChat, send, decide,
  }
}

export type Chat = ReturnType<typeof useChat>
