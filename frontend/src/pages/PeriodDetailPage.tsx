import { useState } from 'react'
import { useParams, Link, useNavigate } from 'react-router'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { fetchPeriodDetail, reopenPeriod, deletePeriod } from '../api/periods'
import { clearAllTransactions } from '../api/transactions'
import Layout from '../components/Layout'
import PageHeader from '../components/PageHeader'
import StatusBadge from '../components/StatusBadge'
import SvgIcon from '../components/SvgIcon'
import ConfirmDialog from '../components/ConfirmDialog'
import DocumentsPanel from '../components/close/DocumentsPanel'
import { useConfirm } from '../hooks/useConfirm'
import { useRefreshPeriod } from '../hooks/useRefreshPeriod'
import { useToast } from '../contexts/useToast'
import { fmtPeriod } from '../utils/format'

/** A month at a glance: its documents, counts and status. The close itself runs in the wizard. */
export default function PeriodDetailPage() {
  const { periodId = '' } = useParams<{ periodId: string }>()
  const qc = useQueryClient()
  const navigate = useNavigate()
  const refresh = useRefreshPeriod(periodId)
  const { ask, confirmDialog } = useConfirm()
  const toast = useToast()
  const [showDelete, setShowDelete] = useState(false)

  const { data } = useQuery({ queryKey: ['period', periodId], queryFn: () => fetchPeriodDetail(periodId), staleTime: 30_000 })

  const reopen = useMutation({
    mutationFn: () => reopenPeriod(periodId),
    onSuccess: () => { refresh(); qc.invalidateQueries({ queryKey: ['periods'] }) },
    onError: (e: Error) => toast.error(e.message),
  })
  const clearAll = useMutation({
    mutationFn: () => clearAllTransactions(periodId),
    onSuccess: () => { refresh(); toast.success('Transactions cleared') },
    onError: (e: Error) => toast.error(e.message),
  })
  const del = useMutation({
    mutationFn: () => deletePeriod(periodId),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ['periods'] }); navigate('/periods') },
    onError: (e: Error) => toast.error(e.message),
  })

  if (!data) return <Layout><p className="muted">Loading…</p></Layout>

  const { period, documents, staged_count, approved_count, posted_count, transaction_count } = data
  const closed = period.status === 'closed'
  const parsed = documents.filter((d) => d.parse_status === 'complete').length

  return (
    <Layout activePeriod={period}>
      <div className="page">
        <Link to="/periods" className="btn btn-ghost btn-sm" style={{ marginBottom: 12, marginLeft: -8 }}>
          <SvgIcon name="arrowLeft" size={14} /> All periods
        </Link>
        <PageHeader
          eyebrow="Period"
          title={fmtPeriod(period.period_start)}
          subtitle={`${period.period_start} → ${period.period_end}${period.closed_at ? ` · closed ${period.closed_at.slice(0, 10)}` : ''}`}
          badge={<StatusBadge status={period.status} />}
          actions={
            <div className="row gap-2">
              {closed && (
                <button className="btn btn-secondary" disabled={reopen.isPending} onClick={() => reopen.mutate()}>Reopen</button>
              )}
              <Link to={`/periods/${periodId}/close`} className="btn btn-primary">
                <SvgIcon name="zap" size={14} /> {closed ? 'View close' : 'Continue close'}
              </Link>
            </div>
          }
        />

        <div className="card mb-4">
          <div className="card-bd">
            <div className="summary-stats">
              <div className="summary-stat">
                <div className="summary-stat-value">{documents.length}</div>
                <div className="summary-stat-label">Documents</div>
                <div className="summary-stat-sub">{parsed} parsed</div>
              </div>
              <div className="summary-stat">
                <div className="summary-stat-value">{transaction_count}</div>
                <div className="summary-stat-label">Transactions</div>
                <div className="summary-stat-sub">{staged_count} to review · {approved_count} approved</div>
              </div>
              <div className="summary-stat">
                <div className="summary-stat-value">{posted_count}</div>
                <div className="summary-stat-label">Posted</div>
                <div className="summary-stat-sub">to the journal</div>
              </div>
            </div>
          </div>
        </div>

        <DocumentsPanel periodId={periodId} data={data} />

        <div className="card mt-4">
          <div className="card-hd"><div className="card-title" style={{ color: 'var(--red)' }}>Danger zone</div></div>
          <div className="card-bd stack gap-4">
            {!closed && staged_count + approved_count > 0 && (
              <div>
                <button className="btn btn-danger" disabled={clearAll.isPending}
                  onClick={() => ask({ title: 'Clear all transactions?', message: `All ${staged_count + approved_count} staged and approved transaction(s) will be deleted. Posted transactions are not affected.`, danger: true, confirmLabel: 'Clear all', onConfirm: () => clearAll.mutate() })}>
                  Clear all transactions
                </button>
                <p className="muted mt-2" style={{ fontSize: 12 }}>Deletes staged and approved transactions. Posted ones stay.</p>
              </div>
            )}
            <div>
              <button className="btn btn-danger" onClick={() => setShowDelete(true)}>Delete period</button>
              <p className="muted mt-2" style={{ fontSize: 12 }}>Permanently deletes this period and everything in it.</p>
            </div>
          </div>
        </div>

        {showDelete && (
          <ConfirmDialog
            title="Delete period"
            danger
            confirmText={fmtPeriod(period.period_start)}
            confirmLabel="Delete this period"
            pending={del.isPending}
            pendingLabel="Deleting…"
            message={<>All documents, transactions, and journal entries for this period will be permanently deleted. This cannot be undone. Type <strong>{fmtPeriod(period.period_start)}</strong> to confirm.</>}
            onConfirm={() => del.mutate()}
            onCancel={() => setShowDelete(false)}
          />
        )}
        {confirmDialog}
      </div>
    </Layout>
  )
}
