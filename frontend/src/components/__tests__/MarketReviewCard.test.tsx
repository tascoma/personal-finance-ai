import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import MarketReviewCard from '../close/MarketReviewCard'
import { ToastContext } from '../../contexts/useToast'
import type { MarketReview } from '../../types'

const api = vi.hoisted(() => ({ closeMarketAdjustments: vi.fn() }))
vi.mock('../../api/supabase', () => ({ supabase: {} }))
vi.mock('../../api/close', () => ({ closeMarketAdjustments: api.closeMarketAdjustments }))

const review = (otherGaps: string[] = []): MarketReview => ({
  adjustments: [
    { account_code: 111103, account_name: 'HSA – Investments', amount: '-633.71', already_posted: '-486.71' },
    { account_code: 111102, account_name: 'Merrill – Roth 401(k)', amount: '-3258.45', already_posted: '0' },
  ],
  other_gaps: otherGaps,
})

function renderCard(r: MarketReview) {
  const onDone = vi.fn()
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ToastContext.Provider value={{ success: vi.fn(), error: vi.fn(), info: vi.fn() }}>
        <MarketReviewCard periodId="p1" review={r} canEdit onDone={onDone} />
      </ToastContext.Provider>
    </QueryClientProvider>,
  )
  return onDone
}

describe('MarketReviewCard', () => {
  beforeEach(() => vi.clearAllMocks())

  it('shows the month’s movement and posts only what is approved', async () => {
    api.closeMarketAdjustments.mockResolvedValue({ current_step: 'close' })
    const onDone = renderCard(review())
    expect(screen.getByText('($633.71)')).toBeInTheDocument()
    expect(screen.getByText('($486.71)')).toBeInTheDocument() // already posted, to be replaced

    await userEvent.click(screen.getByLabelText('Approve Merrill – Roth 401(k)'))
    await userEvent.click(screen.getByRole('button', { name: 'Post 1 adjustment' }))

    expect(api.closeMarketAdjustments).toHaveBeenCalledWith('p1', [111103])
    expect(onDone).toHaveBeenCalledWith({ current_step: 'close' })
  })

  it('selects nothing and warns while another account has a gap', () => {
    renderCard(review(['HSA – Cash (100201)']))
    expect(screen.getByText(/HSA – Cash \(100201\) doesn’t tie out yet/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Post 0 adjustments' })).toBeDisabled()
  })
})
