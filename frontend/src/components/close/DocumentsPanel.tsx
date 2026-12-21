import { useRef, useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { ingestStream } from '../../api/close'
import { deleteDocument, parseDocument, unpostDocument, setDocumentSourceAccount, uploadDocument } from '../../api/documents'
import { addManualTransactions } from '../../api/transactions'
import { useRefreshPeriod } from '../../hooks/useRefreshPeriod'
import { useConfirm } from '../../hooks/useConfirm'
import { useToast } from '../../contexts/useToast'
import StatusBadge from '../StatusBadge'
import EmptyState from '../EmptyState'
import SvgIcon from '../SvgIcon'
import type { OrchestrationEvent, PeriodDetailResponse } from '../../types'

type LogEntry = { label: string; detail?: string; status: 'running' | 'done' | 'error' | 'warn' }

function applyEvent(log: LogEntry[], ev: OrchestrationEvent): LogEntry[] {
  const last = (patch: Partial<LogEntry>) =>
    log.length === 0 ? log : [...log.slice(0, -1), { ...log[log.length - 1], ...patch }]
  const plural = (n: number | undefined, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`
  switch (ev.event) {
    case 'planning':
      return [...log, { label: 'Planning documents…', status: 'running' }]
    case 'planned':
      return last({ label: `Routing ${plural(ev.doc_count, 'document')}`, status: 'done' })
    case 'parsing':
      return [...log, { label: ev.file_name ?? '', detail: `${ev.index} of ${ev.total}`, status: 'running' }]
    case 'parsed':
      if (ev.status === 'complete') return last({ status: 'done', detail: ev.txn_count != null ? plural(ev.txn_count, 'transaction') : undefined })
      if (ev.status === 'needs_review') return last({ status: 'warn', detail: 'needs review: no source account matched' })
      return last({ status: 'error', detail: ev.error ? `failed: ${ev.error}` : 'failed' })
    case 'classifying':
      return [...log, { label: 'Classifying transactions…', status: 'running' }]
    case 'complete': {
      const done = ev.classifier_ran ? last({ status: 'done', detail: `${plural(ev.classifier_updated, 'transaction')} classified` }) : log
      return ev.transfers_matched
        ? [...done, { label: `${plural(ev.transfers_matched, 'bank row')} matched to other documents`, detail: 'see Review → Matched', status: 'done' }]
        : done
    }
    case 'error':
      return [...last({ status: 'error' }), { label: ev.message ?? 'An error occurred', status: 'error' }]
    default:
      return log
  }
}

interface Props {
  periodId: string
  data: PeriodDetailResponse
  /** Called after an ingest run finishes, with the close state refetched. */
  onIngested?: () => void
}

/** Upload, parse and manage a period's documents, and add manual transactions. */
export default function DocumentsPanel({ periodId, data, onIngested }: Props) {
  const refresh = useRefreshPeriod(periodId)
  const { ask, confirmDialog } = useConfirm()
  const toast = useToast()
  const fileInputRef = useRef<HTMLInputElement>(null)
  const [dragging, setDragging] = useState(false)
  const [uploading, setUploading] = useState<string[]>([])
  const [log, setLog] = useState<LogEntry[]>([])
  const [ingesting, setIngesting] = useState(false)
  const [txnRows, setTxnRows] = useState([{ date: '', desc: '', amount: '', acct: '' }])

  const { period, documents, accounts, has_pending_documents, posted_doc_ids } = data
  const canEdit = period.status === 'open'
  const fail = (e: Error) => toast.error(e.message)

  async function upload(files: FileList | File[]) {
    for (const f of Array.from(files)) {
      setUploading((u) => [...u, f.name])
      const fd = new FormData()
      fd.append('file', f)
      try {
        await uploadDocument(periodId, fd)
      } catch (e) {
        toast.error(`Could not upload ${f.name}: ${e instanceof Error ? e.message : 'unknown error'}`)
      } finally {
        setUploading((u) => u.filter((n) => n !== f.name))
      }
    }
    await refresh()
  }

  async function ingest() {
    setIngesting(true)
    setLog([])
    try {
      for await (const ev of ingestStream(periodId)) setLog((l) => applyEvent(l, ev))
    } catch (e) {
      setLog((l) => applyEvent(l, { event: 'error', message: e instanceof Error ? e.message : 'Unexpected error' }))
    } finally {
      setIngesting(false)
      await refresh()
      onIngested?.()
    }
  }

  const deleteDoc = useMutation({ mutationFn: (id: string) => deleteDocument(periodId, id), onSuccess: refresh, onError: fail })
  const reparse = useMutation({ mutationFn: (id: string) => parseDocument(periodId, id), onSuccess: refresh, onError: fail })
  const unpost = useMutation({ mutationFn: (id: string) => unpostDocument(periodId, id), onSuccess: refresh, onError: fail })
  const setSource = useMutation({
    mutationFn: ({ id, code }: { id: string; code: number | null }) => setDocumentSourceAccount(periodId, id, code),
    onSuccess: refresh,
    onError: fail,
  })
  const addManual = useMutation({
    mutationFn: () => addManualTransactions(periodId, {
      transactions: txnRows
        .filter((r) => r.date && r.desc && r.amount && r.acct)
        .map((r) => ({ txn_date: r.date, description: r.desc, amount: r.amount, account_code: parseInt(r.acct, 10) })),
    }),
    onSuccess: () => { refresh(); setTxnRows([{ date: '', desc: '', amount: '', acct: '' }]); toast.success('Manual transactions added') },
    onError: fail,
  })
  const busy = ingesting || reparse.isPending
  const setRow = (i: number, patch: Partial<(typeof txnRows)[number]>) =>
    setTxnRows((rs) => rs.map((r, j) => (j === i ? { ...r, ...patch } : r)))

  return (
    <div className="stack gap-4">
      {canEdit && (
        <div
          className={`dropzone ${dragging ? 'dragging' : ''}`}
          onDragOver={(e) => { e.preventDefault(); setDragging(true) }}
          onDragEnter={(e) => { e.preventDefault(); setDragging(true) }}
          onDragLeave={() => setDragging(false)}
          onDrop={(e) => { e.preventDefault(); setDragging(false); if (e.dataTransfer.files) upload(e.dataTransfer.files) }}
          onClick={() => fileInputRef.current?.click()}
        >
          <div className="dropzone-icon"><SvgIcon name="upload" size={20} /></div>
          <div className="dropzone-title">Drop statements, paystubs, or mortgage docs</div>
          <div className="dropzone-hint">PDF, CSV, or XLSX · type and account are detected when you parse</div>
          <input
            ref={fileInputRef}
            type="file"
            multiple
            accept=".pdf,.csv,.xlsx"
            style={{ display: 'none' }}
            onChange={(e) => { if (e.target.files) upload(e.target.files) }}
          />
        </div>
      )}

      <div className="card">
        <div className="card-hd">
          <div>
            <div className="card-title">Documents</div>
            <div className="card-sub">
              {documents.length} total · {documents.filter((d) => d.parse_status === 'complete').length} parsed
              {uploading.length > 0 && ` · uploading ${uploading.join(', ')}`}
            </div>
          </div>
          {canEdit && has_pending_documents && (
            <button className="btn btn-secondary btn-sm" disabled={busy} onClick={ingest}>
              {ingesting ? <span className="spinner" /> : <SvgIcon name="sparkles" size={13} />}
              {ingesting ? 'Parsing…' : 'Parse all pending'}
            </button>
          )}
        </div>
        {busy && <div className="progress-bar"><div className="progress-bar-fill" /></div>}
        {documents.length === 0 ? (
          <EmptyState icon="file" message="No documents uploaded yet." hint={canEdit ? 'Drop files above, or click to choose them.' : 'This period is closed.'} />
        ) : (
          <div className="card-bd-flush">
            {documents.map((doc) => {
              const parsed = doc.parse_status === 'complete'
              const editable = canEdit && doc.document_type !== 'manual'
              return (
                <div className="doc-row" key={doc.document_id}>
                  <div className="doc-icon"><SvgIcon name={doc.file_name.endsWith('.pdf') ? 'pdf' : 'csv'} size={16} /></div>
                  <div>
                    <div className="doc-name">{doc.file_name}</div>
                    <div className="doc-meta row gap-2">
                      <span className="badge badge--ghost">{doc.document_type.replace(/_/g, ' ')}</span>
                      {canEdit ? (
                        <select
                          className="inp inp--xs"
                          style={{ fontSize: 12, width: 'auto', minWidth: 180 }}
                          value={doc.source_account_code ?? ''}
                          onChange={(e) => setSource.mutate({ id: doc.document_id, code: e.target.value ? parseInt(e.target.value, 10) : null })}
                        >
                          <option value="">— source account —</option>
                          {accounts.map((a) => <option key={a.account_code} value={a.account_code}>{a.account_code} · {a.account_name}</option>)}
                        </select>
                      ) : (
                        <span className="muted">→ {doc.source_account_code ?? '—'}</span>
                      )}
                    </div>
                  </div>
                  <StatusBadge status={doc.parse_status} />
                  <div className="row gap-2">
                    {editable && (doc.parse_status === 'pending' || doc.parse_status === 'failed') && (
                      <button className="btn btn-primary btn-sm" disabled={busy}
                        onClick={() => (doc.document_type === 'unknown' ? ingest() : reparse.mutate(doc.document_id))}>
                        Parse
                      </button>
                    )}
                    {editable && parsed && !posted_doc_ids.includes(doc.document_id) && (
                      <button className="btn btn-secondary btn-sm" disabled={busy}
                        onClick={() => ask({ title: 'Reparse document?', message: 'Its transactions will be replaced.', confirmLabel: 'Reparse', onConfirm: () => reparse.mutate(doc.document_id) })}>
                        Reparse
                      </button>
                    )}
                    {canEdit && posted_doc_ids.includes(doc.document_id) && (
                      <button className="btn btn-secondary btn-sm" disabled={unpost.isPending}
                        onClick={() => ask({ title: 'Unpost document?', message: 'Its journal entries are removed and its transactions go back to approved.', confirmLabel: 'Unpost', onConfirm: () => unpost.mutate(doc.document_id) })}>
                        Unpost
                      </button>
                    )}
                    {canEdit && (
                      <button className="btn btn-ghost btn-sm" style={{ color: 'var(--red)' }} disabled={deleteDoc.isPending}
                        onClick={() => ask({ title: 'Delete this document?', message: 'The document and its parsed transactions will be permanently deleted.', danger: true, confirmLabel: 'Delete', onConfirm: () => deleteDoc.mutate(doc.document_id) })}>
                        <SvgIcon name="trash" size={13} />
                      </button>
                    )}
                  </div>
                </div>
              )
            })}
          </div>
        )}
      </div>

      {log.length > 0 && (
        <div className="parse-log">
          {log.map((entry, i) => (
            <div key={i} className={`parse-log-item parse-log-item--${entry.status}`}>
              <div className="parse-log-icon">
                {entry.status === 'running'
                  ? <span className="spinner" style={{ width: 13, height: 13 }} />
                  : entry.status === 'done'
                    ? <SvgIcon name="check" size={13} strokeWidth={2.5} />
                    : <span style={{ fontSize: 12 }}>{entry.status === 'warn' ? '!' : '✕'}</span>}
              </div>
              <div className="parse-log-text">
                <div className="parse-log-label">{entry.label}</div>
                {entry.detail && <div className="parse-log-detail">{entry.detail}</div>}
              </div>
            </div>
          ))}
        </div>
      )}

      {canEdit && (
        <div className="card">
          <div className="card-hd">
            <div>
              <div className="card-title">Manual transactions</div>
              <div className="card-sub">Transactions no statement covers. Negative is an outflow, positive an inflow.</div>
            </div>
          </div>
          <div className="card-bd-sm">
            <div className="tbl-scroll">
              <table className="tbl" style={{ marginBottom: 8 }}>
                <thead>
                  <tr><th style={{ width: 140 }}>Date</th><th>Description</th><th style={{ width: 120 }}>Amount</th><th style={{ width: 240 }}>Account</th><th style={{ width: 36 }} /></tr>
                </thead>
                <tbody>
                  {txnRows.map((row, i) => (
                    <tr key={i}>
                      <td><input type="date" className="inp inp--sm" style={{ width: '100%' }} value={row.date} onChange={(e) => setRow(i, { date: e.target.value })} /></td>
                      <td><input type="text" className="inp inp--sm" style={{ width: '100%' }} placeholder="e.g. Cash gift" value={row.desc} onChange={(e) => setRow(i, { desc: e.target.value })} /></td>
                      <td><input type="number" step="0.01" className="inp inp--sm mono" style={{ width: '100%' }} placeholder="-1234.56" value={row.amount} onChange={(e) => setRow(i, { amount: e.target.value })} /></td>
                      <td>
                        <select className="inp inp--sm" style={{ width: '100%' }} value={row.acct} onChange={(e) => setRow(i, { acct: e.target.value })}>
                          <option value="">— account —</option>
                          {accounts.map((a) => <option key={a.account_code} value={a.account_code}>{a.account_code} · {a.account_name}</option>)}
                        </select>
                      </td>
                      <td><button className="icon-btn" style={{ color: 'var(--red)' }} onClick={() => setTxnRows((rs) => rs.filter((_, j) => j !== i))}><SvgIcon name="x" size={12} /></button></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="row gap-2">
              <button className="btn btn-ghost btn-sm" onClick={() => setTxnRows((rs) => [...rs, { date: '', desc: '', amount: '', acct: '' }])}>
                <SvgIcon name="plus" size={12} /> Add row
              </button>
              <button className="btn btn-primary btn-sm" disabled={addManual.isPending} onClick={() => addManual.mutate()}>
                {addManual.isPending ? 'Adding…' : 'Add transactions'}
              </button>
            </div>
          </div>
        </div>
      )}
      {confirmDialog}
    </div>
  )
}
