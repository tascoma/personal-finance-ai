import { useState, type ReactNode } from 'react'
import { useParams, Link } from 'react-router'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { fetchPeriodDetail } from '../api/periods'
import { fetchCloseState, closePost, closeSaveBalances, closeReconcile, closeFinish } from '../api/close'
import { fetchReconcilePage } from '../api/reconciliation'
import Layout from '../components/Layout'
import PageHeader from '../components/PageHeader'
import StatusBadge from '../components/StatusBadge'
import SvgIcon from '../components/SvgIcon'
import DocumentsPanel from '../components/close/DocumentsPanel'
import ReviewPanel from '../components/close/ReviewPanel'
import JournalEntriesPanel from '../components/close/JournalEntriesPanel'
import ReconcilePanel from '../components/close/ReconcilePanel'
import MarketReviewCard from '../components/close/MarketReviewCard'
import { useConfirm } from '../hooks/useConfirm'
import { useRefreshPeriod } from '../hooks/useRefreshPeriod'
import { useToast } from '../contexts/useToast'
import { CLOSE_STEPS, canOpen, stepIndex, stepState } from '../utils/closeSteps'
import { closingEntryRows, rollupRows, type ClosingRow } from '../utils/closing'
import { fmtDebitCredit, fmtMoney, fmtPeriod } from '../utils/format'
import type { CloseState, CloseStepKey, ReconcilePageResponse, ReconciliationAnalysis } from '../types'

const TITLES: Record<CloseStepKey, { title: string; sub: string }> = {
  ingest: { title: 'Documents', sub: 'Upload every statement for the month and parse it. Parsing routes, extracts and classifies each one.' },
  review: { title: 'Review transactions', sub: 'Fix any account that looks wrong, then approve. Reject duplicates.' },
  post: { title: 'Post to the journal', sub: 'Approved transactions become journal entries. Add any entry no statement covers.' },
  balances: { title: 'Stated balances', sub: 'The month-end balance each statement shows. Suggestions are marked; check them before saving.' },
  reconcile: { title: 'Reconcile', sub: 'Compare the journal with your stated balances.' },
  close: { title: 'Close the month', sub: 'Posts the closing entries and the equity rollup, and locks the month, in one step.' },
}

export default function CloseWizardPage() {
  const { periodId = '' } = useParams<{ periodId: string }>()
  const qc = useQueryClient()
  const refresh = useRefreshPeriod(periodId)
  const { ask, confirmDialog } = useConfirm()
  const toast = useToast()
  const [open, setOpen] = useState<CloseStepKey | null>(null)
  const [balanceValues, setBalanceValues] = useState<Record<number, string>>({})
  const [analysis, setAnalysis] = useState<ReconciliationAnalysis | null>(null)

  const { data: periodData } = useQuery({ queryKey: ['period', periodId], queryFn: () => fetchPeriodDetail(periodId), staleTime: 30_000 })
  const { data: state } = useQuery({ queryKey: ['close', periodId], queryFn: () => fetchCloseState(periodId), staleTime: 30_000 })
  const { data: reconData } = useQuery({
    queryKey: ['reconcile', periodId],
    queryFn: () => fetchReconcilePage(periodId),
    staleTime: 30_000,
    enabled: open === 'close',
  })

  // Open on the step the backend says the month is on, once.
  if (open === null && state) setOpen(state.current_step)

  const suggestion = (code: number) => state?.suggested_balances.find((b) => b.account_code === code)
  const initialBalance = (code: number): string | undefined =>
    periodData?.stated_balances[code] ?? suggestion(code)?.stated_balance

  /** After a step's call: show the new state and go to the step it names. */
  function moveTo(next: CloseState) {
    qc.setQueryData(['close', periodId], next)
    refresh()
    setOpen(next.current_step)
  }
  async function afterIngest() {
    const next = await qc.fetchQuery({ queryKey: ['close', periodId], queryFn: () => fetchCloseState(periodId), staleTime: 0 })
    setOpen(next.current_step)
  }
  const fail = (what: string) => (e: Error) => toast.error(`${what}: ${e.message}`)

  const post = useMutation({ mutationFn: () => closePost(periodId), onSuccess: moveTo, onError: fail('Could not post') })
  const saveBalances = useMutation({
    mutationFn: () => closeSaveBalances(
      periodId,
      (periodData?.balance_accounts ?? [])
        .map((a) => ({ account_code: a.account_code, stated_balance: balanceValues[a.account_code] ?? initialBalance(a.account_code) ?? '' }))
        .filter((b) => b.stated_balance !== ''),
    ),
    onSuccess: (d) => { setBalanceValues({}); moveTo(d) },
    onError: fail('Could not save balances'),
  })
  const reconcile = useMutation({
    mutationFn: () => closeReconcile(periodId),
    onSuccess: (d) => { setAnalysis(d.analysis ?? null); moveTo(d) },
    onError: fail('Could not reconcile'),
  })
  const finish = useMutation({
    mutationFn: () => closeFinish(periodId),
    onSuccess: (d) => { moveTo(d); qc.invalidateQueries({ queryKey: ['periods'] }); toast.success('Month closed') },
    onError: fail('Could not close'),
  })

  if (!periodData || !state || open === null) return <Layout><p className="muted">Loading…</p></Layout>

  const { period } = periodData
  const canEdit = period.status === 'open'
  const step = stepState(state, open)
  const done = step?.done ?? false
  const nextKey = CLOSE_STEPS[stepIndex(open) + 1]?.key

  const continueBtn = nextKey && (
    <button className={`btn ${done ? 'btn-primary' : 'btn-secondary'}`} disabled={!done} onClick={() => setOpen(nextKey)}>
      Continue <SvgIcon name="arrow" size={14} />
    </button>
  )
  const actionBtn = (label: string, pendingLabel: string, pending: boolean, onClick: () => void, disabled = false) => (
    <button className="btn btn-primary" disabled={pending || disabled} onClick={onClick}>
      {pending ? pendingLabel : label}
    </button>
  )
  const actions: Record<CloseStepKey, ReactNode> = {
    ingest: continueBtn,
    review: continueBtn,
    post: done || !canEdit ? continueBtn : actionBtn('Post transactions', 'Posting…', post.isPending, () => post.mutate()),
    balances: canEdit ? actionBtn('Save balances', 'Saving…', saveBalances.isPending, () => saveBalances.mutate()) : continueBtn,
    // While market adjustments wait for approval, the card above holds the step's main button.
    reconcile: !canEdit || done || state.market_review
      ? <>{canEdit && <button className="btn btn-secondary" disabled={reconcile.isPending} onClick={() => reconcile.mutate()}>Reconcile again</button>}{continueBtn}</>
      : actionBtn('Reconcile', 'Reconciling…', reconcile.isPending, () => reconcile.mutate()),
    close: canEdit && actionBtn('Close month', 'Closing…', finish.isPending, () => ask({
      title: `Close ${fmtPeriod(period.period_start)}?`,
      message: `${closeResult(reconData)}Posts the closing entries and the equity rollup, and locks the month. You can reopen it later.`,
      confirmLabel: 'Close month',
      onConfirm: () => finish.mutate(),
    }), !!step?.blocked_reason),
  }

  return (
    <Layout activePeriod={period}>
      <div className="page">
        <Link to={`/periods/${period.period_id}`} className="btn btn-ghost btn-sm" style={{ marginBottom: 12, marginLeft: -8 }}>
          <SvgIcon name="arrowLeft" size={14} /> {fmtPeriod(period.period_start)}
        </Link>
        <PageHeader eyebrow="Close" title={`Close ${fmtPeriod(period.period_start)}`} badge={<StatusBadge status={period.status} />} />

        <div className="wizard-shell">
          <nav className="wizard-side">
            {CLOSE_STEPS.map((s, i) => {
              const reachable = canOpen(state, s.key)
              const isDone = stepState(state, s.key)?.done
              const cls = [isDone && 'done', s.key === open && 'active', !reachable && 'disabled'].filter(Boolean).join(' ')
              return (
                <div
                  key={s.key}
                  className={`wizard-step ${cls}`}
                  role="button"
                  aria-disabled={!reachable}
                  aria-current={s.key === open ? 'step' : undefined}
                  onClick={() => reachable && setOpen(s.key)}
                >
                  <div className="wizard-step-num">{isDone ? <SvgIcon name="check" size={12} strokeWidth={2.5} /> : i + 1}</div>
                  <div>
                    <div className="wizard-step-name">{s.name}</div>
                    <div className="wizard-step-hint">{s.hint}</div>
                  </div>
                  <div className="wizard-step-connector" />
                </div>
              )
            })}
          </nav>

          <div className="wizard-body">
            <div className="wizard-body-hd">
              <div className="wizard-body-title">{TITLES[open].title}</div>
              <div className="wizard-body-sub">{TITLES[open].sub}</div>
            </div>
            <div className="wizard-body-bd">
              {step?.blocked_reason && (
                <p className="mb-4" role="status" style={{ fontSize: 12.5, color: 'var(--amber)' }}>{step.blocked_reason}</p>
              )}
              {open === 'ingest' && <DocumentsPanel periodId={periodId} data={periodData} onIngested={afterIngest} />}
              {open === 'review' && <ReviewPanel periodId={periodId} />}
              {open === 'post' && <JournalEntriesPanel periodId={periodId} />}
              {open === 'balances' && (
                <div className="stack">
                  {periodData.balance_accounts.map((a) => {
                    const hint = periodData.stated_balances[a.account_code] == null && balanceValues[a.account_code] == null && suggestion(a.account_code)
                    return (
                      <div className="spread" key={a.account_code} style={{ padding: '12px 0', borderBottom: '1px solid var(--line)' }}>
                        <div>
                          <div style={{ fontSize: 13, fontWeight: 500 }}>{a.account_name}</div>
                          <div className="muted mono" style={{ fontSize: 11.5 }}>{a.account_code} · {a.sub_category}{a.is_memo && ' · optional'}</div>
                        </div>
                        <div className="row gap-2">
                          {hint && <span className="muted" style={{ fontSize: 11 }}>{hint.source === 'statement' ? 'from statement' : 'carried forward'}</span>}
                          <input
                            className="inp mono"
                            style={{ width: 150, textAlign: 'right' }}
                            type="number"
                            step="0.01"
                            aria-label={`${a.account_name} balance`}
                            disabled={!canEdit}
                            value={balanceValues[a.account_code] ?? initialBalance(a.account_code) ?? ''}
                            placeholder="0.00"
                            onChange={(e) => setBalanceValues((prev) => ({ ...prev, [a.account_code]: e.target.value }))}
                          />
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
              {open === 'reconcile' && (
                <div className="stack gap-4">
                  {state.market_review && (
                    <MarketReviewCard key={state.market_review.adjustments.map((a) => `${a.account_code}:${a.amount}`).join(',')}
                      periodId={periodId} review={state.market_review} canEdit={canEdit} onDone={moveTo} />
                  )}
                  <ReconcilePanel periodId={periodId} accounts={periodData.accounts} periodEnd={period.period_end} analysis={analysis} />
                </div>
              )}
              {open === 'close' && (canEdit ? <ClosingPreview data={reconData} /> : (
                <div className="stack gap-3" style={{ alignItems: 'center', padding: 32 }}>
                  <div style={{ width: 64, height: 64, borderRadius: '50%', background: 'var(--green-bg)', color: 'var(--green)', display: 'grid', placeItems: 'center' }}>
                    <SvgIcon name="check" size={32} strokeWidth={2.2} />
                  </div>
                  <div style={{ fontSize: 22, fontWeight: 600 }}>Closed</div>
                  <p className="muted text-center">{fmtPeriod(period.period_start)} is locked. Reopen it from the month's page to change anything.</p>
                </div>
              ))}
            </div>
            <div className="wizard-body-ft">
              <span />
              <div className="row gap-2">{actions[open]}</div>
            </div>
          </div>
        </div>
      </div>
      {confirmDialog}
    </Layout>
  )
}

/** The entries closing will post: income and expense to the income summary, then the rollup. */
/** "Net loss of $X goes to net worth. " for the close dialog, or nothing before the preview loads. */
function closeResult(data?: ReconcilePageResponse): string {
  if (!data) return ''
  const net = closeNet(data)
  return `Net ${net < 0 ? 'loss' : 'income'} of ${fmtMoney(Math.abs(net))} goes to net worth. `
}

/** Net income (positive) or loss the close rolls into net worth. */
function closeNet(data: ReconcilePageResponse): number {
  // Once closing entries are posted (a reopened month), 300103 holds the net.
  return parseFloat(data.temp_preview.closing_posted ? data.equity_preview.net_income_balance : data.temp_preview.net_income)
}

/** The entries closing will post, as `close.finish` posts them: one closing entry, then the rollup. */
function ClosingPreview({ data }: { data?: ReconcilePageResponse }) {
  if (!data) return <p className="muted">Loading…</p>
  const net = closeNet(data)
  return (
    <div className="stack gap-4">
      <ClosingEntryCard title="Closing entry: income and expense to net income" rows={closingEntryRows(data.temp_preview)} />
      {net !== 0 && (
        <ClosingEntryCard title={`Equity rollup: net ${net < 0 ? 'loss' : 'income'} to net worth`} rows={rollupRows(net)} />
      )}
    </div>
  )
}

function ClosingEntryCard({ title, rows }: { title: string; rows: ClosingRow[] }) {
  return (
    <div className="card">
      <div className="card-hd"><div className="card-title">{title}</div><span className="badge badge--ghost">preview</span></div>
      <div className="tbl-scroll">
        <table className="tbl">
          <thead><tr><th>Account</th><th className="text-right">Debit</th><th className="text-right">Credit</th></tr></thead>
          <tbody>
            {rows.map((r, i) => (
              <tr key={i}>
                <td className="mono" style={{ fontSize: 13 }}>{r.name}</td>
                <td className="mono text-right">{fmtDebitCredit(r.debit)}</td>
                <td className="mono text-right">{fmtDebitCredit(r.credit)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}
