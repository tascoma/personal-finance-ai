import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { fetchReconcilePage, analyzeReconciliation } from '../../api/reconciliation'
import { useToast } from '../../contexts/useToast'
import Banner from '../Banner'
import StatusBadge from '../StatusBadge'
import SvgIcon from '../SvgIcon'
import ManualEntryForm from './ManualEntryForm'
import type { Account, ReconciliationAnalysis } from '../../types'

function fmtGap(gap: string) {
  const n = parseFloat(gap)
  if (n === 0) return <span className="color-green">$0.00</span>
  return <span className={Math.abs(n) > 5 ? 'color-red fw-600' : 'color-amber'}>{n.toFixed(2)}</span>
}

/** Width of a computed-vs-stated bar, as a percentage; 0 when both balances are 0. */
function barPct(computed: string, stated: string, which: 'computed' | 'stated'): number {
  const c = parseFloat(computed)
  const st = parseFloat(stated)
  const scale = Math.max(Math.abs(c), Math.abs(st))
  if (!scale || !Number.isFinite(scale)) return 0
  return Math.min(100, Math.abs((which === 'computed' ? c : st) / scale) * 100)
}

interface Props {
  periodId: string
  accounts: Account[]
  periodEnd: string
  /** The analysis `POST /close/reconcile` returned, when gaps remained. */
  analysis: ReconciliationAnalysis | null
}

/** The Reconcile step: computed against stated balances, and why they differ. */
export default function ReconcilePanel({ periodId, accounts, periodEnd, analysis: fromRun }: Props) {
  const qc = useQueryClient()
  const toast = useToast()
  const [adding, setAdding] = useState(false)
  const { data } = useQuery({ queryKey: ['reconcile', periodId], queryFn: () => fetchReconcilePage(periodId), staleTime: 30_000 })
  const analyze = useMutation({
    mutationFn: () => analyzeReconciliation(periodId),
    onSuccess: (d) => qc.setQueryData(['reconcile', periodId], d),
    onError: (e: Error) => toast.error(e.message),
  })

  if (!data) return <p className="muted">Loading reconciliation…</p>
  const { period, details, ran, has_non_investment_gaps } = data
  const canEdit = period.status === 'open'
  const analysis = data.analysis ?? fromRun
  const gaps = details.filter((d) => d.status !== 'reconciled')
  const nameOf = Object.fromEntries(details.map((d) => [d.account_code, d.account_name]))

  return (
    <div className="stack gap-4">
      <div className="kpi-grid kpi-4">
        <div className="kpi"><div className="kpi-label">Accounts</div><div className="kpi-value">{details.length}</div></div>
        <div className="kpi"><div className="kpi-label">Reconciled</div><div className="kpi-value color-green">{details.length - gaps.length}</div></div>
        <div className="kpi"><div className="kpi-label">With gaps</div><div className="kpi-value color-amber">{gaps.length}</div></div>
        <div className="kpi"><div className="kpi-label">Total gap</div><div className="kpi-value">${gaps.reduce((s, d) => s + Math.abs(parseFloat(d.gap)), 0).toFixed(2)}</div></div>
      </div>

      {!ran ? (
        <p className="muted">Not reconciled yet. Reconcile compares the journal with your stated balances. Market movement on investment accounts is proposed for you to review; nothing is posted until you approve it.</p>
      ) : (
        <>
          {analysis ? (
            <div className="card" style={{ background: 'linear-gradient(135deg, var(--accent-tint), transparent 60%)' }}>
              <div className="card-hd"><div className="card-title row gap-2"><SvgIcon name="sparkles" size={14} />Why the gaps</div></div>
              <div className="card-bd stack gap-3">
                <p className="muted-2" style={{ lineHeight: 1.55 }}>{analysis.overall_summary}</p>
                {analysis.accounts.map((a) => {
                  const color = a.severity === 'high' ? 'var(--red)' : a.severity === 'medium' ? 'var(--amber)' : 'var(--green)'
                  return (
                    <div key={a.account_code} className="analysis-row" style={{ borderLeft: `3px solid ${color}` }}>
                      <div className="fw-600 mb-2" style={{ fontSize: 13 }}>{a.account_code} · {nameOf[a.account_code] ?? ''}</div>
                      {a.likely_causes.length > 0 && <div className="cause"><span className="muted fw-600">Causes: </span>{a.likely_causes.join('; ')}</div>}
                      {a.suggested_actions.length > 0 && <div className="fix"><span className="muted fw-600">Actions: </span>{a.suggested_actions.join('; ')}</div>}
                    </div>
                  )
                })}
              </div>
            </div>
          ) : has_non_investment_gaps && canEdit && (
            <Banner variant="accent">
              Some accounts have gaps.
              <button className="btn btn-secondary btn-sm" style={{ marginLeft: 'auto' }} disabled={analyze.isPending} onClick={() => analyze.mutate()}>
                <SvgIcon name="sparkles" size={13} />{analyze.isPending ? 'Analyzing…' : 'Explain gaps'}
              </button>
            </Banner>
          )}

          <div className="card">
            <div className="card-hd">
              <div className="card-title">Account balances</div>
              {canEdit && gaps.length > 0 && !adding && (
                <button className="btn btn-secondary btn-sm" onClick={() => setAdding(true)}><SvgIcon name="plus" size={13} />Adjusting entry</button>
              )}
            </div>
            {details.map((d) => (
              <div key={d.recon_id} className="recon-row">
                <div className="spread mb-3">
                  <div>
                    <div className="fw-600" style={{ fontSize: 13.5 }}>{d.account_code} · {d.account_name}</div>
                    {d.is_investment && <div className="muted" style={{ fontSize: 11 }}>gaps are proposed as unrealized gain or loss</div>}
                  </div>
                  <div className="row gap-4">
                    <div className="mono fw-600" style={{ fontSize: 16 }}>{fmtGap(d.gap)}</div>
                    {d.status === 'reconciled' && <StatusBadge status="reconciled" />}
                  </div>
                </div>
                {(['computed', 'stated'] as const).map((which) => (
                  <div key={which} style={{ display: 'grid', gridTemplateColumns: '90px 1fr 120px', gap: 12, alignItems: 'center', marginBottom: 4 }}>
                    <span className="muted" style={{ fontSize: 11.5 }}>{which === 'computed' ? 'Computed' : 'Stated'}</span>
                    <div className="gap-bar-wrap">
                      <div style={{ height: '100%', width: `${barPct(d.computed_balance, d.stated_balance, which)}%`, background: which === 'computed' ? 'var(--accent)' : parseFloat(d.gap) === 0 ? 'var(--green)' : 'var(--amber)', borderRadius: 4 }} />
                    </div>
                    <span className="mono text-right" style={{ fontSize: 12.5 }}>{parseFloat(which === 'computed' ? d.computed_balance : d.stated_balance).toFixed(2)}</span>
                  </div>
                ))}
              </div>
            ))}
          </div>
        </>
      )}
      {adding && (
        <ManualEntryForm periodId={periodId} accounts={accounts} defaultDate={periodEnd} sourceType="adjusting" onDone={() => setAdding(false)} />
      )}
    </div>
  )
}
