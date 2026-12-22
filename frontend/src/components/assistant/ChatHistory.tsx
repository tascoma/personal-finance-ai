import { useQuery } from '@tanstack/react-query'
import { listChats, type ChatSession } from '../../api/chat'
import SvgIcon from '../SvgIcon'
import { CHATS_KEY } from './useChat'

interface Props {
  activeId: string | null
  onOpen: (id: string) => void
  onDelete: (chat: ChatSession) => void
}

const day = (iso: string) =>
  new Date(iso).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })

export default function ChatHistory({ activeId, onOpen, onDelete }: Props) {
  const { data, error } = useQuery({ queryKey: CHATS_KEY, queryFn: listChats })

  if (error) return <p className="assistant-note">Couldn't load your chats: {error.message}</p>
  if (!data) return <p className="assistant-note">Loading…</p>
  if (data.length === 0) return <p className="assistant-note">No past chats yet.</p>
  return (
    <ul className="assistant-history">
      {data.map((chat) => {
        const title = chat.title ?? 'Untitled chat'
        return (
          <li key={chat.id} className={chat.id === activeId ? 'is-active' : undefined}>
            <button className="assistant-history-open" onClick={() => onOpen(chat.id)}>
              <span className="assistant-history-title">{title}</span>
              <span className="assistant-history-date">{day(chat.updated_at)}</span>
            </button>
            <button className="icon-btn" aria-label={`Delete ${title}`} title="Delete" onClick={() => onDelete(chat)}>
              <SvgIcon name="trash" size={14} />
            </button>
          </li>
        )
      })}
    </ul>
  )
}
