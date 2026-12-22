import { useLayoutEffect, useRef } from 'react'
import type { ChatMessage } from '../../api/chat'
import ChangeCards from './ChangeCards'
import Markdown from './Markdown'

interface Props {
  messages: ChatMessage[]
  waiting: boolean
  /** The lookup in progress, by tool name. */
  tool: string | null
  /** A turn is running, so nothing can be approved or denied. */
  busy: boolean
  onDecide: (decisions: Record<string, boolean>) => void
}

// What each of the backend's tools (app/tools/) is doing, in the user's words.
const TOOL_LABELS: Record<string, string> = {
  list_accounts: 'Checking your accounts…',
  suggest_account: 'Working out a new account…',
  create_account: 'Preparing the change…',
  list_periods: 'Checking your months…',
  income_statement: 'Reading income and spending…',
  balance_sheet: 'Reading the balance sheet…',
  cash_flow: 'Reading the cash flow…',
  where_net_income_went: 'Following your net income…',
  retirement_savings_rate: 'Working out your savings rate…',
  net_worth_trend: 'Reading your net worth…',
  account_activity: 'Reading an account…',
  search_transactions: 'Searching transactions…',
  pending_transactions: 'Checking pending transactions…',
  close_status: 'Checking the close…',
}

// Within this many pixels of the bottom counts as following the chat.
const FOLLOW_THRESHOLD = 60

export default function MessageList({ messages, waiting, tool, busy, onDecide }: Props) {
  const scroller = useRef<HTMLDivElement>(null)
  const following = useRef(true)

  // Keep the newest text in view as it streams, unless the user scrolled up to read. A message
  // they just sent always jumps to the bottom.
  useLayoutEffect(() => {
    const el = scroller.current
    if (!el) return
    if (messages[messages.length - 1]?.role === 'user') following.current = true
    if (following.current) el.scrollTop = el.scrollHeight
  }, [messages, waiting])

  function onScroll() {
    const el = scroller.current
    if (el) following.current = el.scrollHeight - el.scrollTop - el.clientHeight < FOLLOW_THRESHOLD
  }

  return (
    <div className="assistant-messages" ref={scroller} onScroll={onScroll} role="log" aria-label="Messages">
      {messages.map((m) => (
        <div key={m.id} className={`assistant-msg assistant-msg--${m.role}`}>
          {m.role === 'assistant' ? <Markdown text={m.content} /> : m.content}
          {m.changes && <ChangeCards changes={m.changes} busy={busy} onDecide={onDecide} />}
        </div>
      ))}
      {waiting && (
        <div className="assistant-typing" role="status" aria-label="The assistant is thinking">
          <span /><span /><span />
          {tool && TOOL_LABELS[tool] && <em>{TOOL_LABELS[tool]}</em>}
        </div>
      )}
    </div>
  )
}
