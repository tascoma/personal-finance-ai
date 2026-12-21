import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ReviewPanel from '../close/ReviewPanel'
import { ToastContext } from '../../contexts/useToast'
import type { JournalPageResponse, MatchedTransaction, RawTransaction } from '../../types'

const row = (id: string, description: string, amount: string, extra: Partial<RawTransaction> = {}): RawTransaction => ({
  raw_txn_id: id, document_id: 'bank', period_id: 'p1', txn_date: '2026-11-05', description, amount,
  suggested_account_code: null, classifier_confidence: '0', is_flagged: false, is_duplicate: false,
  matched_txn_id: null, dedup_hash: null, status: 'staged', journal_entry_id: null, created_at: '', ...extra,
})
const matched: MatchedTransaction = { ...row('m1', 'PAYROLL', '2784.77', { matched_txn_id: 'net' }), matched_with: 'paystub net pay, Nov 5' }

const page: JournalPageResponse = {
  period: { period_id: 'p1', period_start: '2026-11-01', period_end: '2026-11-30', status: 'open', closed_at: null, created_at: '' },
  accounts: [], staged: [row('s1', 'ELECTRICITY', '-88.10')], approved: [], matched: [matched],
  entries: [], has_unclassified: false, documents: [], docs_missing_source: [],
}

const api = vi.hoisted(() => ({ fetchJournalPage: vi.fn(), unmatchTransaction: vi.fn() }))
vi.mock('../../api/supabase', () => ({ supabase: {} }))
vi.mock('../../api/journal', () => ({ fetchJournalPage: api.fetchJournalPage, classifyTransactions: vi.fn() }))
vi.mock('../../api/documents', () => ({ setDocumentSourceAccount: vi.fn() }))
vi.mock('../../api/transactions', () => ({
  approveTransaction: vi.fn(), unapproveTransaction: vi.fn(), rejectTransaction: vi.fn(), approveAllStaged: vi.fn(),
  unapproveAll: vi.fn(), rejectAllStaged: vi.fn(), updateTransactionAccount: vi.fn(), unmatchTransaction: api.unmatchTransaction,
}))

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn() }
  return render(
    <QueryClientProvider client={qc}>
      <ToastContext.Provider value={toast}>
        <ReviewPanel periodId="p1" />
      </ToastContext.Provider>
    </QueryClientProvider>,
  )
}

describe('ReviewPanel matched transfers', () => {
  beforeEach(() => vi.clearAllMocks())

  it('lists a matched bank row with what it matched, apart from the rows to review', async () => {
    api.fetchJournalPage.mockResolvedValue(page)
    renderPanel()
    expect(await screen.findByText('ELECTRICITY')).toBeInTheDocument()
    expect(screen.queryByText('PAYROLL')).not.toBeInTheDocument()

    await userEvent.click(screen.getByText('Matched'))
    const tr = screen.getByText('PAYROLL').closest('tr')!
    expect(within(tr).getByText('paystub net pay, Nov 5')).toBeInTheDocument()
  })

  it('unmatching moves the row back among the rows to review', async () => {
    api.fetchJournalPage.mockResolvedValueOnce(page).mockResolvedValue({ ...page, matched: [], staged: [...page.staged, row('m1', 'PAYROLL', '2784.77')] })
    api.unmatchTransaction.mockResolvedValue(row('m1', 'PAYROLL', '2784.77'))
    renderPanel()
    await userEvent.click(await screen.findByText('Matched'))
    await userEvent.click(screen.getByRole('button', { name: 'Unmatch' }))

    expect(api.unmatchTransaction).toHaveBeenCalledWith('p1', 'm1')
    await userEvent.click(await screen.findByText('To review'))
    expect(await screen.findByText('PAYROLL')).toBeInTheDocument()
  })

  it('has no Matched tab when nothing is matched', async () => {
    api.fetchJournalPage.mockResolvedValue({ ...page, matched: [] })
    renderPanel()
    await screen.findByText('ELECTRICITY')
    expect(screen.queryByText('Matched')).not.toBeInTheDocument()
  })
})
