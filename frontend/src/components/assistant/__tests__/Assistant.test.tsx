import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Link, MemoryRouter, Route, Routes } from 'react-router'

vi.mock('../../../api/chat', () => ({
  MAX_MESSAGE_LENGTH: 20_000,
  listChats: vi.fn(),
  getChat: vi.fn(),
  createChat: vi.fn(),
  deleteChat: vi.fn(),
  sendChatMessage: vi.fn(),
  decideChanges: vi.fn(),
}))

import * as api from '../../../api/chat'
import type { ChatMessage, ChatSession, ChatTurn, ProposedChange } from '../../../api/chat'
import Assistant from '../Assistant'

const session = (id: string, title: string | null): ChatSession => ({
  id, title, created_at: '2026-12-20T12:00:00Z', updated_at: '2026-12-20T12:00:00Z',
})
const message = (id: string, role: ChatMessage['role'], content: string): ChatMessage => ({
  id, role, content, changes: null, created_at: '2026-12-20T12:00:00Z',
})
const change = (id: string, name: string, status: ProposedChange['status'] = 'pending'): ProposedChange => ({
  id, title: 'Add an account', reason: 'It will repeat.', fields: [{ label: 'Name', value: name }], status,
})
const proposal = (...changes: ProposedChange[]): ChatTurn => ({
  ...turn('I got a dog', 'Worth its own line.'),
  assistant: { ...message('a1', 'assistant', 'Worth its own line.'), changes },
})
const turn = (question: string, answer: string): ChatTurn => ({
  user: message('u1', 'user', question),
  assistant: message('a1', 'assistant', answer),
  decided: null,
  title: 'A title',
})

/** Holds the reply open, so a test can stream pieces and finish or fail it. */
function holdReply() {
  let onDelta!: (text: string) => void
  let onTool!: (name: string) => void
  let finish!: (turn: ChatTurn) => void
  let fail!: (err: Error) => void
  vi.mocked(api.sendChatMessage).mockImplementationOnce((_id, _content, _periodId, deltaCb, toolCb) => {
    onDelta = deltaCb
    onTool = toolCb
    return new Promise((resolve, reject) => { finish = resolve; fail = reject })
  })
  return {
    delta: (text: string) => act(() => onDelta(text)),
    tool: (name: string) => act(() => onTool(name)),
    finish: (t: ChatTurn) => act(async () => finish(t)),
    fail: (msg: string) => act(async () => fail(new Error(msg))),
  }
}

function renderApp(path = '/') {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/" element={<Link to="/ledger">Go to ledger</Link>} />
          <Route path="/ledger" element={<p>The ledger</p>} />
        </Routes>
        <Assistant />
      </MemoryRouter>
    </QueryClientProvider>,
  )
  return userEvent.setup()
}

const open = (user: ReturnType<typeof userEvent.setup>) =>
  user.click(screen.getByRole('button', { name: 'Ask the assistant' }))
const input = () => screen.getByRole('textbox', { name: 'Message' })

beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(api.createChat).mockResolvedValue(session('s1', null))
  vi.mocked(api.listChats).mockResolvedValue([session('s1', 'Dining'), session('s2', null)])
  vi.mocked(api.deleteChat).mockResolvedValue(undefined)
})

describe('Assistant', () => {
  it('opens ready to type, and closes on Escape', async () => {
    const user = renderApp()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    await open(user)
    expect(input()).toHaveFocus()
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Ask the assistant' })).toHaveFocus()
    expect(api.createChat).not.toHaveBeenCalled() // looking doesn't create a chat
  })

  it('streams a reply, and creates the chat only once', async () => {
    const reply = holdReply()
    const user = renderApp()
    await open(user)
    await user.type(input(), 'Hi{Enter}')
    expect(screen.getByText('Hi')).toBeInTheDocument()
    expect(input()).toHaveValue('')
    expect(screen.getByRole('status', { name: /thinking/ })).toBeInTheDocument()

    reply.delta('Hel')
    reply.delta('lo **there**')
    expect(screen.queryByRole('status', { name: /thinking/ })).not.toBeInTheDocument()
    expect(screen.getByText('there').tagName).toBe('STRONG')

    await reply.finish(turn('Hi', 'Hello **there**'))
    expect(screen.getAllByText('there')).toHaveLength(1)
    expect(screen.getByText('A title')).toBeInTheDocument()

    vi.mocked(api.sendChatMessage).mockResolvedValueOnce(turn('More', 'Sure'))
    await user.type(input(), 'More{Enter}')
    await screen.findByText('Sure')
    expect(api.createChat).toHaveBeenCalledTimes(1)
    expect(vi.mocked(api.sendChatMessage).mock.calls.map((c) => c.slice(0, 2))).toEqual([
      ['s1', 'Hi'], ['s1', 'More'],
    ])
  })

  it('says what it is looking up until the text goes on', async () => {
    const reply = holdReply()
    const user = renderApp()
    await open(user)
    await user.type(input(), 'Hi{Enter}')
    reply.tool('income_statement')
    expect(screen.getByRole('status')).toHaveTextContent('Reading income and spending…')
    reply.delta('Let me check.')
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    reply.tool('load_capability') // no label of its own: just the dots
    expect(screen.getByRole('status')).toHaveTextContent('')
    await reply.finish(turn('Hi', 'Done'))
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
  })

  it.each([['/periods/p1/close', 'p1'], ['/periods/p1', 'p1'], ['/periods', null], ['/', null]])(
    'on %s, sends period %s',
    async (path, periodId) => {
      vi.mocked(api.sendChatMessage).mockResolvedValueOnce(turn('Hi', 'ok'))
      const user = renderApp(path)
      await open(user)
      await user.type(input(), 'Hi{Enter}')
      await screen.findByText('ok')
      expect(vi.mocked(api.sendChatMessage).mock.calls[0][2]).toBe(periodId)
    },
  )

  it('gives the message back when the turn fails', async () => {
    const reply = holdReply()
    const user = renderApp()
    await open(user)
    await user.type(input(), 'Hi{Enter}')
    reply.delta('Hel')
    await reply.fail('The assistant is busy.')
    expect(screen.getByRole('alert')).toHaveTextContent('The assistant is busy.')
    expect(screen.queryByText('Hel')).not.toBeInTheDocument()
    expect(input()).toHaveValue('Hi')
  })

  it('keeps the chat, and a reply still streaming, across pages and closing', async () => {
    const reply = holdReply()
    const user = renderApp()
    await open(user)
    await user.type(input(), 'Hi{Enter}')
    await user.click(screen.getByText('Go to ledger'))
    expect(screen.getByText('The ledger')).toBeInTheDocument()
    expect(screen.getByRole('dialog')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Close' }))
    reply.delta('Hello')
    await reply.finish(turn('Hi', 'Hello again'))
    await open(user)
    expect(screen.getByText('Hello again')).toBeInTheDocument()
  })

  it('does not send an empty message, or a second one while replying', async () => {
    const reply = holdReply()
    const user = renderApp()
    await open(user)
    await user.type(input(), '   {Enter}')
    expect(api.sendChatMessage).not.toHaveBeenCalled()
    await user.type(input(), 'One{Enter}')
    await user.type(input(), 'Two{Enter}')
    expect(api.sendChatMessage).toHaveBeenCalledTimes(1)
    expect(input()).toHaveValue('Two')
    await reply.finish(turn('One', 'ok'))
  })

  it('opens a past chat, and starts a new one', async () => {
    vi.mocked(api.getChat).mockResolvedValue({
      session: session('s1', 'Dining'),
      messages: [message('m1', 'user', 'Old question'), message('m2', 'assistant', 'Old answer')],
    })
    const user = renderApp()
    await open(user)
    await user.click(screen.getByRole('button', { name: 'Past chats' }))
    await user.click(await screen.findByRole('button', { name: /^Dining/ }))
    expect(await screen.findByText('Old answer')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'New chat' }))
    expect(screen.queryByText('Old answer')).not.toBeInTheDocument()
  })

  it('deletes a chat only after confirming', async () => {
    const user = renderApp()
    await open(user)
    await user.click(screen.getByRole('button', { name: 'Past chats' }))
    await user.click(await screen.findByRole('button', { name: 'Delete Dining' }))
    expect(api.deleteChat).not.toHaveBeenCalled()
    vi.mocked(api.listChats).mockResolvedValue([])
    const confirm = screen.getByText('Delete this chat?').closest('.modal') as HTMLElement
    await user.click(within(confirm).getByRole('button', { name: 'Delete' }))
    await waitFor(() => expect(api.deleteChat).toHaveBeenCalledWith('s1'))
    expect(await screen.findByText('No past chats yet.')).toBeInTheDocument()
  })

  it.each([['Approve', true, 'Approved'], ['Deny', false, 'Denied']] as const)(
    '%s answers a proposed change',
    async (button, approved, label) => {
      const proposed = proposal(change('c1', 'Pet Care'))
      vi.mocked(api.sendChatMessage).mockResolvedValueOnce(proposed)
      let finish!: (t: ChatTurn) => void
      vi.mocked(api.decideChanges).mockImplementationOnce(() => new Promise((resolve) => { finish = resolve }))
      const user = renderApp('/periods/p1')
      await open(user)
      await user.type(input(), 'I got a dog{Enter}')
      const card = await screen.findByRole('group', { name: 'Add an account' })
      expect(card).toHaveTextContent('Pet Care')
      expect(card).toHaveTextContent('It will repeat.')

      await user.click(within(card).getByRole('button', { name: button }))
      expect(vi.mocked(api.decideChanges).mock.calls[0].slice(0, 3)).toEqual(['s1', { c1: approved }, 'p1'])
      expect(within(card).getByRole('button', { name: button })).toBeDisabled()
      expect(screen.getByRole('status', { name: /thinking/ })).toBeInTheDocument()

      await act(async () => finish({
        user: null,
        assistant: message('a2', 'assistant', 'All set.'),
        decided: { ...proposed.assistant, changes: [change('c1', 'Pet Care', approved ? 'approved' : 'denied')] },
        title: 'A title',
      }))
      expect(screen.getByText('All set.')).toBeInTheDocument()
      expect(card).toHaveTextContent(label)
      expect(within(card).queryByRole('button')).not.toBeInTheDocument()
    },
  )

  it('keeps the change waiting when the turn fails', async () => {
    vi.mocked(api.sendChatMessage).mockResolvedValueOnce(proposal(change('c1', 'Pet Care')))
    vi.mocked(api.decideChanges).mockRejectedValueOnce(new Error('The assistant is busy.'))
    const user = renderApp()
    await open(user)
    await user.type(input(), 'I got a dog{Enter}')
    await user.click(await screen.findByRole('button', { name: 'Approve' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('The assistant is busy.')
    expect(screen.getByRole('button', { name: 'Approve' })).toBeEnabled()
  })

  it('answers several changes together', async () => {
    vi.mocked(api.sendChatMessage).mockResolvedValueOnce(proposal(change('c1', 'Pet Care'), change('c2', 'Tuition')))
    vi.mocked(api.decideChanges).mockRejectedValueOnce(new Error('x'))
    const user = renderApp()
    await open(user)
    await user.type(input(), 'I got a dog{Enter}')
    const [first, second] = await screen.findAllByRole('group', { name: 'Add an account' })
    await user.click(within(first).getByRole('button', { name: 'Approve' }))
    expect(api.decideChanges).not.toHaveBeenCalled()
    await user.click(within(second).getByRole('button', { name: 'Deny' }))
    expect(vi.mocked(api.decideChanges).mock.calls[0][1]).toEqual({ c1: true, c2: false })
  })

  it('never loads images a reply asks for', async () => {
    vi.mocked(api.sendChatMessage).mockResolvedValueOnce(
      turn('Hi', 'See ![x](https://example.com/?q=secret) this'),
    )
    const user = renderApp()
    await open(user)
    await user.type(input(), 'Hi{Enter}')
    await screen.findByText(/See/)
    expect(document.querySelector('img')).toBeNull()
  })
})
