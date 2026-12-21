import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { fetchJournalPage, classifyTransactions } from '../../api/journal'
import { approveTransaction, unapproveTransaction, rejectTransaction, approveAllStaged, unapproveAll, rejectAllStaged, updateTransactionAccount, unmatchTransaction } from '../../api/transactions'
import { setDocumentSourceAccount } from '../../api/documents'
import { useRefreshPeriod } from '../../hooks/useRefreshPeriod'
import { useConfirm } from '../../hooks/useConfirm'
import { useToast } from '../../contexts/useToast'
import Banner from '../Banner'
import EmptyState from '../EmptyState'
import Tabs from '../Tabs'
import ConfidencePill from '../ConfidencePill'
import SvgIcon from '../SvgIcon'
import { fmtMoney } from '../../utils/format'
import type { JournalPageResponse, RawTransaction } from '../../types'

/** The Review step: fix accounts, approve or reject the period's staged transactions. */
export default function ReviewPanel({ periodId }: { periodId: string }) {
  const qc = useQueryClient()
  const refresh = useRefreshPeriod(periodId)
  const { ask, confirmDialog } = useConfirm()
  const toast = useToast()
  const [tab, setTab] = useState<'staged' | 'approved' | 'matched'>('staged')
  const key = ['journal', periodId]

  const { data } = useQuery({ queryKey: key, queryFn: () => fetchJournalPage(periodId), staleTime: 30_000 })

  // Optimistic edits: patch the cached page, roll back on error, refetch when settled.
  function edit<V>(mutationFn: (v: V) => Promise<unknown>, patch: (p: JournalPageResponse, v: V) => JournalPageResponse) {
    return {
      mutationFn,
      onMutate: (v: V) => {
        const prev = qc.getQueryData<JournalPageResponse>(key)
        if (prev) qc.setQueryData(key, patch(prev, v))
        return { prev }
      },
      onError: (e: Error, _v: V, ctx?: { prev?: JournalPageResponse }) => {
        if (ctx?.prev) qc.setQueryData(key, ctx.prev)
        toast.error(e.message)
      },
      onSettled: refresh,
    }
  }
  const move = (list: RawTransaction[], status: string) => list.map((t): RawTransaction => ({ ...t, status }))

  const classify = useMutation({
    mutationFn: () => classifyTransactions(periodId),
    onSuccess: (r) => { toast.success(`Classified ${r.count} transaction${r.count === 1 ? '' : 's'}`); refresh() },
    onError: (e: Error) => toast.error(`Classification failed: ${e.message}`),
  })
  const approve = useMutation(edit((id: string) => approveTransaction(periodId, id), (p, id) => ({
    ...p, staged: p.staged.filter((t) => t.raw_txn_id !== id), approved: [...p.approved, ...move(p.staged.filter((t) => t.raw_txn_id === id), 'approved')],
  })))
  const unapprove = useMutation(edit((id: string) => unapproveTransaction(periodId, id), (p, id) => ({
    ...p, approved: p.approved.filter((t) => t.raw_txn_id !== id), staged: [...p.staged, ...move(p.approved.filter((t) => t.raw_txn_id === id), 'staged')],
  })))
  const reject = useMutation(edit((id: string) => rejectTransaction(periodId, id), (p, id) => ({
    ...p, staged: p.staged.filter((t) => t.raw_txn_id !== id),
  })))
  const approveAll = useMutation(edit(() => approveAllStaged(periodId), (p) => ({ ...p, staged: [], approved: [...p.approved, ...move(p.staged, 'approved')] })))
  const undoAll = useMutation(edit(() => unapproveAll(periodId), (p) => ({ ...p, approved: [], staged: [...p.staged, ...move(p.approved, 'staged')] })))
  const rejectAll = useMutation(edit(() => rejectAllStaged(periodId), (p) => ({ ...p, staged: [] })))
  const setAccount = useMutation(edit(
    ({ id, code }: { id: string; code: number }) => updateTransactionAccount(periodId, id, code),
    (p, { id, code }) => ({ ...p, staged: p.staged.map((t) => (t.raw_txn_id === id ? { ...t, suggested_account_code: code, classifier_confidence: '1.000' } : t)) }),
  ))
  // Back among the rows to review (or approved, if it was): classified and posted like any other.
  const unmatch = useMutation(edit((id: string) => unmatchTransaction(periodId, id), (p, id) => {
    const row = p.matched.find((t) => t.raw_txn_id === id)
    const matched = p.matched.filter((t) => t.raw_txn_id !== id)
    if (!row) return { ...p, matched }
    const freed: RawTransaction = { ...row, matched_txn_id: null }
    return row.status === 'approved'
      ? { ...p, matched, approved: [...p.approved, freed] }
      : { ...p, matched, staged: [...p.staged, freed] }
  }))
  const setDocSource = useMutation({
    mutationFn: ({ id, code }: { id: string; code: number }) => setDocumentSourceAccount(periodId, id, code),
    onSuccess: refresh,
    onError: (e: Error) => toast.error(e.message),
  })

  if (!data) return <p className="muted">Loading transactions…</p>

  const { period, accounts, staged, approved, matched = [], has_unclassified, documents, docs_missing_source } = data
  const canEdit = period.status === 'open'
  const accountName = Object.fromEntries(accounts.map((a) => [a.account_code, a.account_name]))
  const docType = Object.fromEntries(documents.map((d) => [d.document_id, d.document_type.replace(/_/g, ' ')]))
  const rows = tab === 'staged' ? staged : approved

  return (
    <div className="stack gap-4">
      {docs_missing_source.length > 0 && (
        <Banner variant="amber" style={{ flexDirection: 'column', alignItems: 'flex-start', gap: 10 }}>
          <div>
            <strong>{docs_missing_source.length} document{docs_missing_source.length > 1 ? 's' : ''} missing a source account.</strong>{' '}
            Set the account its transactions come from before posting.
          </div>
          {docs_missing_source.map((doc) => (
            <div key={doc.document_id} className="row gap-2">
              <span className="muted" style={{ fontSize: 12.5, minWidth: 180 }}>{doc.file_name}</span>
              <select className="inp inp--sm" style={{ minWidth: 220 }} defaultValue="" disabled={!canEdit}
                onChange={(e) => { if (e.target.value) setDocSource.mutate({ id: doc.document_id, code: parseInt(e.target.value, 10) }) }}>
                <option value="">— select account —</option>
                {accounts.map((a) => <option key={a.account_code} value={a.account_code}>{a.account_code} · {a.account_name}</option>)}
              </select>
            </div>
          ))}
        </Banner>
      )}

      <div className="spread">
        <Tabs
          active={tab}
          onChange={(k) => setTab(k as typeof tab)}
          tabs={[
            { key: 'staged', label: 'To review', count: staged.length },
            { key: 'approved', label: 'Approved', count: approved.length },
            ...(matched.length > 0 || tab === 'matched' ? [{ key: 'matched', label: 'Matched', count: matched.length }] : []),
          ]}
        />
        {canEdit && (
          <div className="row gap-2">
            {tab === 'staged' && has_unclassified && (
              <button className="btn btn-secondary btn-sm" disabled={classify.isPending} onClick={() => classify.mutate()}>
                <SvgIcon name="sparkles" size={13} />{classify.isPending ? 'Classifying…' : 'Classify with AI'}
              </button>
            )}
            {tab === 'staged' && staged.length > 0 && (
              <>
                <button className="btn btn-secondary btn-sm" disabled={approveAll.isPending} onClick={() => approveAll.mutate(undefined)}>Approve all</button>
                <button className="btn btn-ghost btn-sm" style={{ color: 'var(--red)' }} disabled={rejectAll.isPending}
                  onClick={() => ask({ title: 'Reject all staged transactions?', message: `All ${staged.length} staged transaction(s) will be deleted.`, danger: true, confirmLabel: 'Reject all', onConfirm: () => rejectAll.mutate(undefined) })}>
                  Reject all
                </button>
              </>
            )}
            {tab === 'approved' && approved.length > 0 && (
              <button className="btn btn-ghost btn-sm" disabled={undoAll.isPending} onClick={() => undoAll.mutate(undefined)}>Undo all</button>
            )}
          </div>
        )}
      </div>

      {tab === 'matched' ? (
        matched.length === 0 ? (
          <EmptyState icon="check" message="No bank rows matched to other documents." />
        ) : (
          <div className="stack gap-2">
            <p className="muted" style={{ fontSize: 12.5, margin: 0 }}>
              These bank rows are the same money another document already books, so they aren't posted.
              Unmatch one to review and post it like any other row.
            </p>
            <div className="tbl-scroll">
              <table className="tbl">
                <thead>
                  <tr><th>Date</th><th>Description</th><th>Same as</th><th className="text-right">Amount</th><th /></tr>
                </thead>
                <tbody>
                  {matched.map((t) => {
                    const n = parseFloat(t.amount)
                    return (
                      <tr key={t.raw_txn_id}>
                        <td className="mono muted" style={{ fontSize: 12, whiteSpace: 'nowrap' }}>{t.txn_date.slice(5)}</td>
                        <td>{t.description}</td>
                        <td className="muted">{t.matched_with}</td>
                        <td className="mono text-right" style={{ color: n < 0 ? 'var(--red)' : 'var(--green)', whiteSpace: 'nowrap' }}>{fmtMoney(n)}</td>
                        <td className="text-right">
                          {canEdit && <button className="btn btn-ghost btn-sm" disabled={unmatch.isPending} onClick={() => unmatch.mutate(t.raw_txn_id)}>Unmatch</button>}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          </div>
        )
      ) : rows.length === 0 ? (
        <EmptyState icon="check" message={tab === 'staged' ? 'Nothing to review.' : 'Nothing approved yet.'} />
      ) : (
        <div className="tbl-scroll">
          <table className="tbl">
            <thead>
              <tr><th>Date</th><th>Description</th><th>Account</th><th>Confidence</th><th className="text-right">Amount</th><th /></tr>
            </thead>
            <tbody>
              {rows.map((t) => {
                const n = parseFloat(t.amount)
                return (
                  <tr key={t.raw_txn_id} style={t.is_flagged ? { background: 'rgba(251,191,36,0.04)' } : undefined}>
                    <td className="mono muted" style={{ fontSize: 12, whiteSpace: 'nowrap' }}>{t.txn_date.slice(5)}</td>
                    <td>
                      <div className="row gap-2">
                        {t.is_flagged && <SvgIcon name="alert" size={13} style={{ color: 'var(--amber)', flexShrink: 0 }} />}
                        <span>{t.description}</span>
                        {t.is_duplicate && <span className="muted" style={{ fontSize: 11 }}>(dup)</span>}
                      </div>
                      {docType[t.document_id] && <div className="muted" style={{ fontSize: 11, marginTop: 2 }}>{docType[t.document_id]}</div>}
                    </td>
                    <td>
                      {canEdit && tab === 'staged' ? (
                        <select className="inp inp--sm" style={{ minWidth: 200 }} value={t.suggested_account_code ?? ''}
                          onChange={(e) => { if (e.target.value) setAccount.mutate({ id: t.raw_txn_id, code: parseInt(e.target.value, 10) }) }}>
                          <option value="">— unclassified —</option>
                          {accounts.map((a) => <option key={a.account_code} value={a.account_code}>{a.account_code} · {a.account_name}</option>)}
                        </select>
                      ) : (
                        <span className="badge badge--ghost">{t.suggested_account_code ? `${t.suggested_account_code} · ${accountName[t.suggested_account_code] ?? ''}` : '—'}</span>
                      )}
                    </td>
                    <td><ConfidencePill confidence={t.classifier_confidence} /></td>
                    <td className="mono text-right" style={{ color: n < 0 ? 'var(--red)' : 'var(--green)', whiteSpace: 'nowrap' }}>{fmtMoney(n)}</td>
                    <td className="text-right">
                      {canEdit && (tab === 'staged' ? (
                        <div className="row gap-2" style={{ justifyContent: 'flex-end' }}>
                          <button className="btn btn-ghost btn-sm" title="Reject" onClick={() => reject.mutate(t.raw_txn_id)}><SvgIcon name="x" size={12} /></button>
                          <button className="btn btn-secondary btn-sm" onClick={() => approve.mutate(t.raw_txn_id)}>Approve</button>
                        </div>
                      ) : (
                        <button className="btn btn-ghost btn-sm" onClick={() => unapprove.mutate(t.raw_txn_id)}>Undo</button>
                      ))}
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
      {confirmDialog}
    </div>
  )
}
