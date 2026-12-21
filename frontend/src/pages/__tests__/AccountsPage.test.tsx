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
  createAlias: vi.fn(),
  deleteTerm: vi.fn(),
}))
vi.mock('../../api/terms', () => api)
vi.mock('../../api/accounts', () => ({
  fetchAccounts: () => Promise.resolve([]),
  createAccount: vi.fn(),
  updateAccount: vi.fn(),
}))

const terms = [
  { id: '1', kind: 'name', display: 'Jane Doe', alias: null, source: 'user', created_at: '2026-01-01T00:00:00Z' },
  { id: '2', kind: 'number', display: '••1234', alias: null, source: 'detected', created_at: '2026-01-01T00:00:00Z' },
  { id: '3', kind: 'alias', display: 'Edward Jones', alias: 'Broker A', source: 'user', created_at: '2026-01-02T00:00:00Z' },
  { id: '4', kind: 'alias', display: 'EJ', alias: 'Broker A', source: 'user', created_at: '2026-01-03T00:00:00Z' },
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

describe('AccountsPage aliases', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.listTerms.mockResolvedValue(terms)
  })

  it('lists aliases apart from private terms and marks the main name', async () => {
    renderPage()
    expect(await screen.findByText('Edward Jones')).toBeInTheDocument()
    expect(screen.getAllByText('Broker A')).toHaveLength(2)
    expect(screen.getAllByText('Main name')).toHaveLength(1)
    // Two private terms carry a source badge; aliases don't.
    expect(screen.getAllByText(/Added by you|Found on a document/)).toHaveLength(2)
    const main = screen.getByText('Main name').closest('tr')
    expect(main).toHaveTextContent('Edward Jones')
  })

  it('adds an alias and clears the inputs', async () => {
    api.createAlias.mockResolvedValue(terms[2])
    const user = userEvent.setup({ delay: null })
    renderPage()
    const name = await screen.findByLabelText('Alias name')
    await user.type(name, 'Bank OZK')
    await user.type(screen.getByLabelText('Alias'), 'Bank A')
    await user.click(screen.getByRole('button', { name: 'Add alias' }))
    expect(api.createAlias).toHaveBeenCalledWith('Bank OZK', 'Bank A')
    await vi.waitFor(() => expect(name).toHaveValue(''))
  })

  it('shows the server detail when an alias is refused', async () => {
    api.createAlias.mockRejectedValue(new Error('An alias is a word and a capital letter'))
    const user = userEvent.setup({ delay: null })
    renderPage()
    await user.type(await screen.findByLabelText('Alias name'), 'Acme')
    await user.type(screen.getByLabelText('Alias'), 'Employer')
    await user.click(screen.getByRole('button', { name: 'Add alias' }))
    expect(await screen.findByText('An alias is a word and a capital letter')).toBeInTheDocument()
  })

  it('deletes an alias', async () => {
    api.deleteTerm.mockResolvedValue(undefined)
    const user = userEvent.setup({ delay: null })
    renderPage()
    await user.click(await screen.findByRole('button', { name: 'Delete EJ' }))
    expect(api.deleteTerm).toHaveBeenCalledWith('4')
  })
})
