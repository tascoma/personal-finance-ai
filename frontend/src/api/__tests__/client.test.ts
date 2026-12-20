import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

vi.mock('../supabase', () => ({
  supabase: {
    auth: {
      getSession: vi.fn(),
      signOut: vi.fn().mockResolvedValue({ error: null }),
    },
  },
}))

import { supabase } from '../supabase'
import { ApiError, get } from '../client'

const fetchMock = vi.fn()

beforeEach(() => {
  vi.clearAllMocks()
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => vi.unstubAllGlobals())

function signedIn(token: string | null) {
  vi.mocked(supabase.auth.getSession).mockResolvedValue({
    data: { session: token ? { access_token: token } : null },
    error: null,
  } as never)
}

describe('api client', () => {
  it('sends the session token to /api', async () => {
    signedIn('abc123')
    fetchMock.mockResolvedValue(new Response(JSON.stringify([1]), { status: 200 }))
    expect(await get('/accounts')).toEqual([1])
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('/api/accounts')
    expect(init.headers.Authorization).toBe('Bearer abc123')
  })

  it('sends no Authorization header when signed out', async () => {
    signedIn(null)
    fetchMock.mockResolvedValue(new Response('{}', { status: 200 }))
    await get('/accounts')
    expect(fetchMock.mock.calls[0][1].headers.Authorization).toBeUndefined()
  })

  it('signs out locally on a 401', async () => {
    signedIn('expired')
    fetchMock.mockResolvedValue(new Response('{}', { status: 401 }))
    await expect(get('/accounts')).rejects.toBeInstanceOf(ApiError)
    expect(supabase.auth.signOut).toHaveBeenCalledWith({ scope: 'local' })
  })
})
