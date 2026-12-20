import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import AccountsPage from '../AccountsPage'

vi.mock('../../components/Layout', () => ({
  default: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}))

const api = vi.hoisted(() => ({
  listTerms: vi.fn(),
  createTerm: vi.fn(),
  deleteTerm: vi.fn(),
}))
vi.mock('../../api/terms', () => api)
vi.mock('../../api/accounts', () => ({
  fetchAccounts: () => Promise.resolve([]),
  createAccount: vi.fn(),
  updateAccount: vi.fn(),
}))

const terms = [
  { id: '1', kind: 'name', display: 'Jane Doe', source: 'user', created_at: '2026-01-01T00:00:00Z' },
  { id: '2', kind: 'number', display: '••1234', source: 'detected', created_at: '2026-01-01T00:00:00Z' },
]

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <AccountsPage />
    </QueryClientProvider>,
  )
}

describe('AccountsPage private terms', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.listTerms.mockResolvedValue(terms)
  })

  it('lists terms with their source label', async () => {
    renderPage()
    expect(await screen.findByText('Jane Doe')).toBeInTheDocument()
    expect(screen.getByText('••1234')).toBeInTheDocument()
    expect(screen.getByText('Added by you')).toBeInTheDocument()
    expect(screen.getByText('Found on a document')).toBeInTheDocument()
  })

  it('adds a term and clears the input', async () => {
    api.createTerm.mockResolvedValue(terms[0])
    const user = userEvent.setup({ delay: null })
    renderPage()
    const box = await screen.findByLabelText('Private term')
    await user.type(box, 'Jane Doe')
    await user.click(screen.getByRole('button', { name: 'Add' }))
    expect(api.createTerm).toHaveBeenCalledWith('Jane Doe')
    await vi.waitFor(() => expect(box).toHaveValue(''))
  })

  it('shows the server detail on error', async () => {
    api.createTerm.mockRejectedValue(new Error('Card numbers are not allowed'))
    const user = userEvent.setup({ delay: null })
    renderPage()
    await user.type(await screen.findByLabelText('Private term'), '4111111111111111')
    await user.click(screen.getByRole('button', { name: 'Add' }))
    expect(await screen.findByText('Card numbers are not allowed')).toBeInTheDocument()
  })

  it('deletes a term', async () => {
    api.deleteTerm.mockResolvedValue(undefined)
    const user = userEvent.setup({ delay: null })
    renderPage()
    await user.click(await screen.findByRole('button', { name: 'Delete Jane Doe' }))
    expect(api.deleteTerm).toHaveBeenCalledWith('1')
  })
})
