import { useEffect, useRef, useState } from 'react'
import { useMatch } from 'react-router'
import { useConfirm } from '../../hooks/useConfirm'
import SvgIcon from '../SvgIcon'
import AssistantPanel from './AssistantPanel'
import { useChat } from './useChat'

/**
 * The circle in the bottom-right corner and the chat panel it opens. Mounted once, outside the
 * routes, so the chat (and a reply still streaming) survives closing the panel and changing page.
 */
export default function Assistant() {
  const [open, setOpen] = useState(false)
  // Outside the routes, so it reads the period from the URL itself.
  const periodId = useMatch('/periods/:periodId/*')?.params.periodId ?? null
  const chat = useChat(periodId)
  const { ask, confirmDialog } = useConfirm()
  const button = useRef<HTMLButtonElement>(null)
  const wasOpen = useRef(false)

  useEffect(() => {
    if (wasOpen.current && !open) button.current?.focus()
    wasOpen.current = open
  }, [open])

  return (
    <>
      {open ? (
        <AssistantPanel
          chat={chat}
          onClose={() => setOpen(false)}
          onDelete={(c) => ask({
            title: 'Delete this chat?',
            message: `“${c.title ?? 'Untitled chat'}” and its messages will be gone for good.`,
            confirmLabel: 'Delete',
            danger: true,
            onConfirm: () => void chat.removeChat(c.id),
          })}
        />
      ) : (
        <button
          ref={button}
          className="assistant-button print-hide"
          aria-label="Ask the assistant"
          data-tip="Ask"
          onClick={() => setOpen(true)}
        >
          <SvgIcon name="chat" size={20} />
        </button>
      )}
      {confirmDialog}
    </>
  )
}
