import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

vi.mock('../supabase', () => ({
  supabase: {
    auth: {
      getSession: vi.fn().mockResolvedValue({ data: { session: null }, error: null }),
      signOut: vi.fn().mockResolvedValue({ error: null }),
    },
  },
}))

import { decideChanges, sendChatMessage } from '../chat'

const fetchMock = vi.fn()
beforeEach(() => {
  fetchMock.mockReset()
  vi.stubGlobal('fetch', fetchMock)
})
afterEach(() => vi.unstubAllGlobals())

/** A streamed response that arrives in these chunks. */
function sse(...chunks: string[]) {
  const encoder = new TextEncoder()
  return new Response(
    new ReadableStream({
      start(controller) {
        for (const chunk of chunks) controller.enqueue(encoder.encode(chunk))
        controller.close()
      },
    }),
  )
}

const turn = {
  user: { id: 'u1', role: 'user', content: 'Hi', created_at: '' },
  assistant: { id: 'a1', role: 'assistant', content: 'Hello', created_at: '' },
  title: 'Greeting',
}

it('decideChanges sends the answers and streams the next turn', async () => {
  fetchMock.mockResolvedValue(sse(`event: done\ndata: ${JSON.stringify({ ...turn, user: null })}\n\n`))
  expect(await decideChanges('s1', { c1: true }, null, vi.fn(), vi.fn())).toEqual({ ...turn, user: null })
  const [url, init] = fetchMock.mock.calls[0]
  expect(url).toBe('/api/chat/sessions/s1/decisions')
  expect(JSON.parse(init.body)).toMatchObject({ decisions: { c1: true }, period_id: null })
})

describe('sendChatMessage', () => {
  it('passes on each piece of the reply, then the saved turn', async () => {
    fetchMock.mockResolvedValue(
      sse(
        ': ping\n\nevent: tool\ndata: {"tool":"cash_flow"}\n\nevent: delta\ndata: {"te',
        'xt":"Hel"}\n\nevent: delta\ndata: {"text":"lo"}\n\n',
        `event: done\ndata: ${JSON.stringify(turn)}\n\n`,
      ),
    )
    const onDelta = vi.fn()
    const onTool = vi.fn()
    expect(await sendChatMessage('s1', 'Hi', 'p1', onDelta, onTool)).toEqual(turn)
    expect(onDelta.mock.calls).toEqual([['Hel'], ['lo']])
    expect(onTool.mock.calls).toEqual([['cash_flow']])

    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('/api/chat/sessions/s1/messages')
    expect(JSON.parse(init.body)).toEqual({
      content: 'Hi',
      period_id: 'p1',
      timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    })
  })

  it("rejects with the server's message on an error event", async () => {
    fetchMock.mockResolvedValue(
      sse('event: delta\ndata: {"text":"Hel"}\n\nevent: error\ndata: {"detail":"The assistant is busy."}\n\n'),
    )
    await expect(sendChatMessage('s1', 'Hi', null, vi.fn(), vi.fn())).rejects.toThrow('The assistant is busy.')
  })

  it('rejects when the stream ends early', async () => {
    fetchMock.mockResolvedValue(sse('event: delta\ndata: {"text":"Hel"}\n\n'))
    await expect(sendChatMessage('s1', 'Hi', null, vi.fn(), vi.fn())).rejects.toThrow('stopped before it finished')
  })
})
