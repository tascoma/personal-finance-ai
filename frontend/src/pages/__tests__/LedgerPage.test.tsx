import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router'
import type { ReactNode } from 'react'
import LedgerPage from '../LedgerPage'

vi.mock('../../components/Layout', () => ({
  default: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}))

vi.mock('../../api/ledger', () => ({
  fetchLedger: () => Promise.resolve({ periods: [], entries_by_period: {}, accounts_by_code: {} }),
}))

function Harness() {
  const navigate = useNavigate()
  const location = useLocation()
  return (
    <>
      <button onClick={() => navigate('/ledger?q=rent')}>search rent</button>
      <output data-testid="search">{location.search}</output>
    </>
  )
}

function renderAt(url: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[url]}>
        <Routes>
          <Route path="/ledger" element={<><LedgerPage /><Harness /></>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

const box = () => screen.findByPlaceholderText(/Filter posted entries/)

describe('LedgerPage filter', () => {
  it('fills the box from ?q=', async () => {
    renderAt('/ledger?q=closing')
    expect(await box()).toHaveValue('closing')
  })

  it('keeps every keystroke and writes it to ?q=', async () => {
    const user = userEvent.setup({ delay: null })
    renderAt('/ledger?q=closing')
    const input = await box()
    await user.clear(input)
    await user.type(input, 'electricity')
    expect(input).toHaveValue('electricity')
    expect(screen.getByTestId('search')).toHaveTextContent('?q=electricity')
  })

  it('takes a new ?q= from a navigation while open', async () => {
    renderAt('/ledger?q=closing')
    const input = await box()
    await userEvent.click(screen.getByText('search rent'))
    expect(input).toHaveValue('rent')
  })
})
