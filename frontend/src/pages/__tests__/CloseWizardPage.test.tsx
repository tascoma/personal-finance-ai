import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router'
import type { ReactNode } from 'react'
import CloseWizardPage from '../CloseWizardPage'
import { ToastContext } from '../../contexts/useToast'
import { CLOSE_STEPS } from '../../utils/closeSteps'
import type { CloseState, CloseStepKey, PeriodDetailResponse } from '../../types'

vi.mock('../../components/Layout', () => ({
  default: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}))

const period = { period_id: 'p1', period_start: '2026-11-01', period_end: '2026-11-30', status: 'open' as const, closed_at: null, created_at: '' }
const account = (code: number, name: string) => ({
  account_code: code, account_name: name, account_type: 'Asset', sub_category: 'Bank', normal_balance: 'debit',
  paystub_mapping: null, is_memo: false, is_active: true,
})
const detail: PeriodDetailResponse = {
  period, transaction_count: 0, staged_count: 0, approved_count: 0, posted_count: 0, unclassified_count: 0,
  documents: [], accounts: [], balance_accounts: [account(100101, 'Checking'), account(100201, 'Savings')],
  stated_balances: {}, has_pending_documents: false, posted_doc_ids: [],
}

function closeState(current: CloseStepKey, blocked: Partial<Record<CloseStepKey, string>> = {}): CloseState {
  const at = CLOSE_STEPS.findIndex((s) => s.key === current)
  return {
    period,
    current_step: current,
    steps: CLOSE_STEPS.map((s, i) => ({ key: s.key, done: i < at, blocked_reason: blocked[s.key] ?? null })),
    suggested_balances: [{ account_code: 100201, stated_balance: '500.00', source: 'carried_forward' }],
  }
}

const api = vi.hoisted(() => ({
  fetchCloseState: vi.fn(),
  closeSaveBalances: vi.fn(),
}))
// The panels import API modules that pull in the real client; CI has no Supabase env.
vi.mock('../../api/supabase', () => ({ supabase: {} }))
vi.mock('../../api/periods', () => ({ fetchPeriodDetail: () => Promise.resolve(detail) }))
vi.mock('../../api/close', () => ({
  fetchCloseState: api.fetchCloseState,
  closeSaveBalances: api.closeSaveBalances,
  closePost: vi.fn(),
  closeRecategorize: vi.fn(),
  closeReconcile: vi.fn(),
  closeFinish: vi.fn(),
  ingestStream: vi.fn(),
}))
vi.mock('../../api/reconciliation', () => ({
  fetchReconcilePage: () => Promise.resolve({ period, details: [], ran: false, has_gaps: false, has_investment_gaps: false, has_non_investment_gaps: false, analysis: null }),
  analyzeReconciliation: vi.fn(),
}))

function renderWizard() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn() }
  return render(
    <QueryClientProvider client={qc}>
      <ToastContext.Provider value={toast}>
        <MemoryRouter initialEntries={['/periods/p1/close']}>
          <Routes><Route path="/periods/:periodId/close" element={<CloseWizardPage />} /></Routes>
        </MemoryRouter>
      </ToastContext.Provider>
    </QueryClientProvider>,
  )
}

const stepButton = (name: string) => screen.getByText(name, { selector: '.wizard-step-name' }).closest('[role="button"]')!

describe('CloseWizardPage', () => {
  beforeEach(() => vi.clearAllMocks())

  it('opens on the step the backend names and shows why it is blocked', async () => {
    api.fetchCloseState.mockResolvedValue(closeState('balances', { balances: '1 account needs a stated balance' }))
    renderWizard()
    expect(await screen.findByText('Stated balances')).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent('1 account needs a stated balance')
    expect(stepButton('Balances')).toHaveAttribute('aria-current', 'step')
  })

  it('disables steps the month has not reached', async () => {
    api.fetchCloseState.mockResolvedValue(closeState('balances'))
    renderWizard()
    await screen.findByText('Stated balances')
    expect(stepButton('Reconcile')).toHaveAttribute('aria-disabled', 'true')
    await userEvent.click(stepButton('Reconcile'))
    expect(stepButton('Balances')).toHaveAttribute('aria-current', 'step')
    expect(stepButton('Post')).toHaveAttribute('aria-disabled', 'false')
  })

  it('fills in suggestions, saves only filled balances, and moves to the step the backend names next', async () => {
    api.fetchCloseState.mockResolvedValue(closeState('balances'))
    api.closeSaveBalances.mockResolvedValue(closeState('reconcile'))
    renderWizard()
    const savings = await screen.findByLabelText('Savings balance')
    expect(savings).toHaveValue(500)
    expect(screen.getByText('carried forward')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Save balances' }))
    expect(api.closeSaveBalances).toHaveBeenCalledWith('p1', [{ account_code: 100201, stated_balance: '500.00' }])
    expect(await screen.findByText('Compare the journal with your stated balances.')).toBeInTheDocument()
    expect(stepButton('Reconcile')).toHaveAttribute('aria-current', 'step')
  })
})
