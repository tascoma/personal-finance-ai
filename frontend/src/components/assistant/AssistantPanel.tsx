import { useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from 'react'
import { MAX_MESSAGE_LENGTH, type ChatSession } from '../../api/chat'
import Banner from '../Banner'
import SvgIcon from '../SvgIcon'
import ChatHistory from './ChatHistory'
import MessageList from './MessageList'
import type { Chat } from './useChat'

interface Props {
  chat: Chat
  onClose: () => void
  onDelete: (chat: ChatSession) => void
}

export default function AssistantPanel({ chat, onClose, onDelete }: Props) {
  const [showHistory, setShowHistory] = useState(false)
  const input = useRef<HTMLTextAreaElement>(null)
  const { draft, sending, loading, messages, error } = chat

  // Grow with the text, up to the max-height in the stylesheet.
  useEffect(() => {
    const el = input.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${el.scrollHeight}px`
  }, [draft, showHistory])

  // Ready to type when the panel opens or another chat does.
  useEffect(() => {
    if (!showHistory) input.current?.focus()
  }, [showHistory, chat.chatId])

  function onSubmit(e: FormEvent) {
    e.preventDefault()
    void chat.send()
  }

  function onInputKeyDown(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault()
      void chat.send()
    }
  }

  return (
    <section
      className="assistant-panel print-hide"
      role="dialog"
      aria-label="Assistant"
      onKeyDown={(e) => { if (e.key === 'Escape') onClose() }}
    >
      <header className="assistant-hd">
        <span className="assistant-title">{showHistory ? 'Past chats' : (chat.title ?? 'Ask')}</span>
        <button
          className="icon-btn"
          aria-label="New chat"
          title="New chat"
          disabled={sending}
          onClick={() => { chat.newChat(); setShowHistory(false); input.current?.focus() }}
        >
          <SvgIcon name="plus" />
        </button>
        <button
          className="icon-btn"
          aria-label="Past chats"
          title="Past chats"
          aria-pressed={showHistory}
          disabled={sending}
          onClick={() => setShowHistory(!showHistory)}
        >
          <SvgIcon name="menu" />
        </button>
        <button className="icon-btn" aria-label="Close" title="Close" onClick={onClose}>
          <SvgIcon name="x" />
        </button>
      </header>

      {error && <div className="assistant-error" role="alert"><Banner variant="red">{error}</Banner></div>}

      {showHistory ? (
        <ChatHistory
          activeId={chat.chatId}
          onOpen={(id) => { setShowHistory(false); void chat.openChat(id) }}
          onDelete={onDelete}
        />
      ) : (
        <>
          {loading ? (
            <p className="assistant-note">Loading…</p>
          ) : messages.length === 0 ? (
            <div className="assistant-empty">
              <SvgIcon name="chat" size={22} />
              <p>How can I help?</p>
              <p className="muted">Ask about your spending, balances, net worth, a transaction or a month's close.</p>
            </div>
          ) : (
            <MessageList
              messages={messages}
              waiting={chat.waiting}
              tool={chat.tool}
              busy={sending}
              onDecide={(decisions) => void chat.decide(decisions)}
            />
          )}
          <form className="assistant-composer" onSubmit={onSubmit}>
            <textarea
              ref={input}
              rows={1}
              value={draft}
              maxLength={MAX_MESSAGE_LENGTH}
              placeholder="Ask a question…"
              aria-label="Message"
              onChange={(e) => chat.setDraft(e.target.value)}
              onKeyDown={onInputKeyDown}
            />
            <button className="btn btn-primary btn-sm" disabled={sending || loading || !draft.trim()}>Send</button>
          </form>
        </>
      )}
    </section>
  )
}
