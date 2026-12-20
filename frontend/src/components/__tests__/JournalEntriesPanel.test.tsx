import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import JournalEntriesPanel from '../close/JournalEntriesPanel'
import { ToastContext } from '../../contexts/useToast'
import type { JournalEntryWithLines } from '../../types'

const period = { period_id: 'p1', period_start: '2026-11-01', period_end: '2026-11-30', status: 'open' as const, closed_at: null, created_at: '' }
const account = (code: number, name: string) => ({
  account_code: code, account_name: name, account_type: 'Asset', sub_category: '', normal_balance: 'debit',
  paystub_mapping: null, is_memo: false, is_active: true,
})
const entry = (id: string, transactions: JournalEntryWithLines['transactions']): JournalEntryWithLines => ({
  entry_id: id, period_id: 'p1', entry_date: '2026-11-19', description: `Entry ${id}`, source_type: 'paystub',
  source_document_id: null, is_adjusting: false, is_closing: false, created_by: 'python', created_at: '',
  lines: [], transactions,
})

const api = vi.hoisted(() => ({ fetchJournalPage: vi.fn(), closeRecategorize: vi.fn() }))
vi.mock('../../api/supabase', () => ({ supabase: {} }))
vi.mock('../../api/journal', () => ({ fetchJournalPage: api.fetchJournalPage, deleteJournalEntry: vi.fn() }))
vi.mock('../../api/close', () => ({ closeRecategorize: api.closeRecategorize }))

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn() }
  render(
    <QueryClientProvider client={qc}>
      <ToastContext.Provider value={toast}>
        <JournalEntriesPanel periodId="p1" />
      </ToastContext.Provider>
    </QueryClientProvider>,
  )
  return toast
}

describe('JournalEntriesPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.fetchJournalPage.mockResolvedValue({
      period,
      accounts: [account(100201, 'HSA – Cash'), account(111103, 'HSA – Investments')],
      approved: [],
      entries: [
        entry('e1', [{ raw_txn_id: 't1', txn_date: '2026-11-19', description: 'HSA CONTR', amount: '-147.00', suggested_account_code: 100201 }]),
        entry('manual', []),
      ],
    })
  })

  it('changes a posted row’s account and reposts its entry', async () => {
    api.closeRecategorize.mockResolvedValue({})
    const toast = renderPanel()
    const buttons = await screen.findAllByRole('button', { name: 'Change accounts' })
    expect(buttons).toHaveLength(1) // not on the entry typed by hand

    await userEvent.click(buttons[0])
    await userEvent.selectOptions(screen.getByLabelText('Account for HSA CONTR'), '111103')

    expect(api.closeRecategorize).toHaveBeenCalledWith('p1', 't1', 111103)
    expect(toast.success).toHaveBeenCalled()
  })

  it('says why a change was refused', async () => {
    api.closeRecategorize.mockRejectedValue(new Error('Unknown account 999999'))
    const toast = renderPanel()
    await userEvent.click(await screen.findByRole('button', { name: 'Change accounts' }))
    await userEvent.selectOptions(screen.getByLabelText('Account for HSA CONTR'), '111103')

    expect(toast.error).toHaveBeenCalledWith('Could not change the account: Unknown account 999999')
  })
})
