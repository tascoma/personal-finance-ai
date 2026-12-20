import { useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { fetchJournalPage, deleteJournalEntry } from '../../api/journal'
import { closeRecategorize } from '../../api/close'
import { useRefreshPeriod } from '../../hooks/useRefreshPeriod'
import { useConfirm } from '../../hooks/useConfirm'
import { useToast } from '../../contexts/useToast'
import EmptyState from '../EmptyState'
import SvgIcon from '../SvgIcon'
import ManualEntryForm from './ManualEntryForm'
import { fmtDebitCredit, fmtMoney } from '../../utils/format'

/** The Post step: the period's journal entries, and entries typed by hand. */
export default function JournalEntriesPanel({ periodId }: { periodId: string }) {
  const refresh = useRefreshPeriod(periodId)
  const { ask, confirmDialog } = useConfirm()
  const toast = useToast()
  const [adding, setAdding] = useState(false)
  // The entry whose rows are open for changing accounts.
  const [editing, setEditing] = useState<string | null>(null)
  const { data } = useQuery({ queryKey: ['journal', periodId], queryFn: () => fetchJournalPage(periodId), staleTime: 30_000 })
  const remove = useMutation({
    mutationFn: (id: string) => deleteJournalEntry(periodId, id),
    onSuccess: refresh,
    onError: (e: Error) => toast.error(e.message),
  })
  const recategorize = useMutation({
    mutationFn: ({ id, code }: { id: string; code: number }) => closeRecategorize(periodId, id, code),
    onSuccess: () => { setEditing(null); refresh(); toast.success('Account changed and entry posted again') },
    onError: (e: Error) => toast.error(`Could not change the account: ${e.message}`),
  })

  if (!data) return <p className="muted">Loading entries…</p>
  const { period, accounts, approved, entries } = data
  const canEdit = period.status === 'open'
  const accountName = Object.fromEntries(accounts.map((a) => [a.account_code, a.account_name]))

  return (
    <div className="stack gap-4">
      <div className="spread">
        <span className="muted" style={{ fontSize: 13 }}>
          {approved.length} approved transaction{approved.length === 1 ? '' : 's'} to post · {entries.length} entr{entries.length === 1 ? 'y' : 'ies'} posted
        </span>
        {canEdit && !adding && (
          <button className="btn btn-secondary btn-sm" onClick={() => setAdding(true)}><SvgIcon name="plus" size={13} />Add entry</button>
        )}
      </div>
      {adding && <ManualEntryForm periodId={periodId} accounts={accounts} defaultDate={period.period_end} onDone={() => setAdding(false)} />}
      {entries.length === 0 ? (
        <div className="card"><EmptyState icon="statements" message="No entries posted yet." /></div>
      ) : (
        entries.map((entry) => {
          const total = entry.lines.reduce((s, l) => s + parseFloat(l.debit_amount), 0)
          const lines = [...entry.lines].sort((a, b) => {
            const aD = parseFloat(a.debit_amount) > 0
            const bD = parseFloat(b.debit_amount) > 0
            return aD !== bD ? (aD ? -1 : 1) : a.account_code - b.account_code
          })
          return (
            <div key={entry.entry_id} className="card">
              <div className="card-hd">
                <div>
                  <div className="card-title">{entry.description}</div>
                  <div className="card-sub mono">{entry.entry_date} · {entry.source_type.replace(/_/g, ' ')}</div>
                </div>
                <div className="row gap-3">
                  <span className="mono fw-600">${total.toFixed(2)}</span>
                  {canEdit && entry.transactions.length > 0 && (
                    <button className="btn btn-ghost btn-sm" onClick={() => setEditing(editing === entry.entry_id ? null : entry.entry_id)}>
                      {editing === entry.entry_id ? 'Done' : 'Change accounts'}
                    </button>
                  )}
                  {canEdit && (
                    <button className="icon-btn" title="Delete entry" disabled={remove.isPending} style={{ color: 'var(--red)' }}
                      onClick={() => ask({ title: 'Delete this entry?', message: 'This journal entry will be permanently deleted.', danger: true, confirmLabel: 'Delete', onConfirm: () => remove.mutate(entry.entry_id) })}>
                      <SvgIcon name="trash" size={14} />
                    </button>
                  )}
                </div>
              </div>
              {editing === entry.entry_id && (
                <div className="tbl-scroll" style={{ borderBottom: '1px solid var(--line)' }}>
                  <table className="tbl">
                    <thead><tr><th>Transaction</th><th className="text-right">Amount</th><th>Account</th></tr></thead>
                    <tbody>
                      {entry.transactions.map((t) => (
                        <tr key={t.raw_txn_id}>
                          <td style={{ fontSize: 13 }}>{t.description}</td>
                          <td className="mono text-right">{fmtMoney(t.amount)}</td>
                          <td>
                            <select className="inp inp--sm" style={{ minWidth: 220 }} aria-label={`Account for ${t.description}`}
                              value={t.suggested_account_code ?? ''} disabled={recategorize.isPending}
                              onChange={(e) => { if (e.target.value) recategorize.mutate({ id: t.raw_txn_id, code: parseInt(e.target.value, 10) }) }}>
                              {accounts.map((a) => <option key={a.account_code} value={a.account_code}>{a.account_code} · {a.account_name}</option>)}
                            </select>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
              <div className="tbl-scroll">
                <table className="tbl">
                  <thead><tr><th>Account</th><th>Memo</th><th className="text-right">Debit</th><th className="text-right">Credit</th></tr></thead>
                  <tbody>
                    {lines.map((line) => (
                      <tr key={line.line_id}>
                        <td className="mono" style={{ fontSize: 13 }}><span className="muted">{line.account_code}</span>{accountName[line.account_code] ? ` · ${accountName[line.account_code]}` : ''}</td>
                        <td className="muted" style={{ fontSize: 12 }}>{line.memo ?? ''}</td>
                        <td className="mono text-right">{fmtDebitCredit(line.debit_amount)}</td>
                        <td className="mono text-right">{fmtDebitCredit(line.credit_amount)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )
        })
      )}
      {confirmDialog}
    </div>
  )
}
