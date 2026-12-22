import { useState } from 'react'
import type { ProposedChange } from '../../api/chat'

const STATUS_LABELS = {
  approved: 'Approved',
  denied: 'Denied',
  failed: 'Not done: it no longer fits',
}

interface Props {
  changes: ProposedChange[]
  busy: boolean
  onDecide: (decisions: Record<string, boolean>) => void
}

/** The changes one reply proposes. They're answered together, once each has a choice. */
export default function ChangeCards({ changes, busy, onDecide }: Props) {
  const [choices, setChoices] = useState<Record<string, boolean>>({})

  function choose(id: string, approved: boolean) {
    const next = { ...choices, [id]: approved }
    if (changes.every((c) => c.id in next)) {
      setChoices({}) // if the turn fails, they can be answered again
      onDecide(next)
    } else {
      setChoices(next)
    }
  }

  return changes.map((change) => (
    <div key={change.id} className="assistant-change" role="group" aria-label={change.title}>
      <div className="assistant-change-title">{change.title}</div>
      {change.reason && <p className="assistant-change-reason">{change.reason}</p>}
      <dl>
        {change.fields.map((f) => (
          <div key={f.label}><dt>{f.label}</dt><dd>{f.value}</dd></div>
        ))}
      </dl>
      {change.status !== 'pending' ? (
        <p className={`assistant-change-status is-${change.status}`}>{STATUS_LABELS[change.status]}</p>
      ) : (
        <div className="row gap-2">
          {([['Approve', true, 'btn-primary'], ['Deny', false, 'btn-ghost']] as const).map(([label, approved, style]) => (
            <button
              key={label}
              className={`btn btn-sm ${style}`}
              disabled={busy}
              aria-pressed={changes.length > 1 ? choices[change.id] === approved : undefined}
              onClick={() => choose(change.id, approved)}
            >
              {label}
            </button>
          ))}
        </div>
      )}
    </div>
  ))
}
