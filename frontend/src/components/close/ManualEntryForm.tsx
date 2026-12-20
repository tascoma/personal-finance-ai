import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { createManualJournalEntry } from '../../api/journal'
import { useRefreshPeriod } from '../../hooks/useRefreshPeriod'
import SvgIcon from '../SvgIcon'
import type { Account } from '../../types'

type Line = { acct: string; debit: string; credit: string; memo: string }
const blank = (): Line => ({ acct: '', debit: '', credit: '', memo: '' })
const sum = (lines: Line[], k: 'debit' | 'credit') => lines.reduce((s, l) => s + (parseFloat(l[k]) || 0), 0)

interface Props {
  periodId: string
  accounts: Account[]
  defaultDate: string
  sourceType?: 'manual' | 'adjusting'
  onDone: () => void
}

/** A balanced journal entry typed by hand: an adjustment, accrual or reconciliation fix. */
export default function ManualEntryForm({ periodId, accounts, defaultDate, sourceType = 'manual', onDone }: Props) {
  const refresh = useRefreshPeriod(periodId)
  const [date, setDate] = useState(defaultDate)
  const [desc, setDesc] = useState('')
  const [type, setType] = useState(sourceType)
  const [lines, setLines] = useState<Line[]>([blank(), blank()])
  const [error, setError] = useState<string | null>(null)

  const save = useMutation({
    mutationFn: () => createManualJournalEntry(periodId, {
      entry_date: date,
      description: desc.trim(),
      source_type: type,
      lines: lines.map((l) => ({ account_code: parseInt(l.acct, 10), debit: l.debit || '0', credit: l.credit || '0', memo: l.memo.trim() || undefined })),
    }),
    onSuccess: () => { refresh(); onDone() },
    onError: (e: Error) => setError(e.message),
  })

  function submit() {
    const dr = sum(lines, 'debit')
    const cr = sum(lines, 'credit')
    if (!date || !desc.trim()) return setError('Date and description are required')
    if (lines.some((l) => !l.acct)) return setError('Every line needs an account')
    if (Math.abs(dr - cr) > 0.005) return setError(`Not balanced: debits ${dr.toFixed(2)} ≠ credits ${cr.toFixed(2)}`)
    setError(null)
    save.mutate()
  }
  const setLine = (i: number, patch: Partial<Line>) => setLines((ls) => ls.map((l, j) => (j === i ? { ...l, ...patch } : l)))
  const numInput = (i: number, k: 'debit' | 'credit') => (
    <input type="number" step="0.01" min="0" placeholder="0.00" className="inp inp--sm mono" style={{ width: '100%', textAlign: 'right' }}
      value={lines[i][k]} onChange={(e) => setLine(i, { [k]: e.target.value })} />
  )

  return (
    <div className="card">
      <div className="card-hd spread">
        <div className="card-title">New journal entry</div>
        <button className="icon-btn" title="Cancel" onClick={onDone}><SvgIcon name="x" size={15} /></button>
      </div>
      <div className="card-bd stack gap-4">
        <div className="form-row">
          <div className="field-group">
            <label className="field-label">Date</label>
            <input type="date" className="inp" style={{ width: 150 }} value={date} onChange={(e) => setDate(e.target.value)} />
          </div>
          <div className="field-group" style={{ flex: 1, minWidth: 220 }}>
            <label className="field-label">Description</label>
            <input type="text" className="inp" style={{ width: '100%' }} placeholder="e.g. Interest not on the statement" value={desc} onChange={(e) => setDesc(e.target.value)} />
          </div>
          <div className="field-group">
            <label className="field-label">Type</label>
            <select className="inp" style={{ width: 140 }} value={type} onChange={(e) => setType(e.target.value as typeof type)}>
              <option value="manual">Manual</option>
              <option value="adjusting">Adjusting</option>
            </select>
          </div>
        </div>
        <div className="tbl-scroll">
          <table className="tbl">
            <thead>
              <tr><th>Account</th><th className="text-right" style={{ width: 110 }}>Debit</th><th className="text-right" style={{ width: 110 }}>Credit</th><th style={{ width: 180 }}>Memo</th><th style={{ width: 32 }} /></tr>
            </thead>
            <tbody>
              {lines.map((line, i) => (
                <tr key={i}>
                  <td>
                    <select className="inp inp--sm" style={{ minWidth: 200 }} value={line.acct} onChange={(e) => setLine(i, { acct: e.target.value })}>
                      <option value="">— account —</option>
                      {accounts.map((a) => <option key={a.account_code} value={a.account_code}>{a.account_code} · {a.account_name}</option>)}
                    </select>
                  </td>
                  <td>{numInput(i, 'debit')}</td>
                  <td>{numInput(i, 'credit')}</td>
                  <td><input type="text" className="inp inp--sm" style={{ width: '100%' }} placeholder="Optional" value={line.memo} onChange={(e) => setLine(i, { memo: e.target.value })} /></td>
                  <td>
                    {lines.length > 2 && (
                      <button className="icon-btn" style={{ color: 'var(--red)' }} onClick={() => setLines((ls) => ls.filter((_, j) => j !== i))}><SvgIcon name="trash" size={13} /></button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
            <tfoot>
              <tr>
                <td><button className="btn btn-ghost btn-sm" onClick={() => setLines((ls) => [...ls, blank()])}><SvgIcon name="plus" size={12} /> Add line</button></td>
                <td className="mono text-right fw-600">{sum(lines, 'debit').toFixed(2)}</td>
                <td className="mono text-right fw-600">{sum(lines, 'credit').toFixed(2)}</td>
                <td colSpan={2} />
              </tr>
            </tfoot>
          </table>
        </div>
        {error && <p style={{ color: 'var(--red)', fontSize: 13, margin: 0 }}>{error}</p>}
        <div className="row gap-2" style={{ justifyContent: 'flex-end' }}>
          <button className="btn btn-ghost btn-sm" onClick={onDone}>Cancel</button>
          <button className="btn btn-primary btn-sm" disabled={save.isPending} onClick={submit}>{save.isPending ? 'Saving…' : 'Save entry'}</button>
        </div>
      </div>
    </div>
  )
}
