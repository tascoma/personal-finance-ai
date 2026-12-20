import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { closeMarketAdjustments } from '../../api/close'
import { useToast } from '../../contexts/useToast'
import Banner from '../Banner'
import { fmtMoney } from '../../utils/format'
import type { CloseState, MarketReview } from '../../types'

/**
 * The Reconcile step's market adjustments: investment gaps reconcile found, posted
 * only once the user approves them. A gap can be a misplaced row rather than the
 * market, so other accounts' gaps are flagged and nothing is selected while they remain.
 */
export default function MarketReviewCard({ periodId, review, canEdit, onDone }: {
  periodId: string
  review: MarketReview
  canEdit: boolean
  onDone: (next: CloseState) => void
}) {
  const toast = useToast()
  const held = review.other_gaps.length > 0
  const [picked, setPicked] = useState<Set<number>>(
    () => new Set(held ? [] : review.adjustments.map((a) => a.account_code)),
  )
  const approve = useMutation({
    mutationFn: () => closeMarketAdjustments(periodId, [...picked]),
    onSuccess: (next) => { toast.success('Market adjustments posted'); onDone(next) },
    onError: (e: Error) => toast.error(`Could not post the adjustments: ${e.message}`),
  })
  const toggle = (code: number) => setPicked((prev) => {
    const next = new Set(prev)
    if (next.has(code)) next.delete(code)
    else next.add(code)
    return next
  })

  return (
    <div className="card">
      <div className="card-hd">
        <div>
          <div className="card-title">Market adjustments to review</div>
          <div className="card-sub">Unrealized gain or loss for each investment gap. Nothing is posted until you approve it.</div>
        </div>
      </div>
      {held && (
        <Banner variant="amber" style={{ margin: '12px 16px 0' }}>
          {review.other_gaps.join(', ')} {review.other_gaps.length === 1 ? 'doesn’t' : 'don’t'} tie out yet. A row posted to the
          wrong account (like a contribution) shows up there and here at once: fix it, reconcile again, then approve.
        </Banner>
      )}
      <div className="tbl-scroll">
        <table className="tbl">
          <thead><tr><th /><th>Account</th><th className="text-right">Market movement</th><th className="text-right">Already posted</th></tr></thead>
          <tbody>
            {review.adjustments.map((a) => (
              <tr key={a.account_code}>
                <td style={{ width: 32 }}>
                  <input type="checkbox" aria-label={`Approve ${a.account_name}`} disabled={!canEdit}
                    checked={picked.has(a.account_code)} onChange={() => toggle(a.account_code)} />
                </td>
                <td className="mono" style={{ fontSize: 13 }}>{a.account_code} · {a.account_name}</td>
                <td className="mono text-right">{fmtMoney(a.amount)}</td>
                <td className="mono text-right muted">{parseFloat(a.already_posted) ? fmtMoney(a.already_posted) : '—'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {canEdit && (
        <div className="row gap-2" style={{ padding: '12px 16px', justifyContent: 'flex-end' }}>
          <button className="btn btn-primary btn-sm" disabled={picked.size === 0 || approve.isPending} onClick={() => approve.mutate()}>
            {approve.isPending ? 'Posting…' : `Post ${picked.size} adjustment${picked.size === 1 ? '' : 's'}`}
          </button>
        </div>
      )}
    </div>
  )
}
