import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, render, screen } from '@testing-library/react'
import type { Session } from '@supabase/supabase-js'
import { AuthProvider } from '../AuthContext'
import { useAuth } from '../useAuth'

type Listener = (event: string, session: Session | null) => void
let listener: Listener | null = null
const unsubscribe = vi.fn()

vi.mock('../../api/supabase', () => ({
  supabase: {
    auth: {
      onAuthStateChange: (cb: Listener) => {
        listener = cb
        return { data: { subscription: { unsubscribe } } }
      },
      signOut: vi.fn().mockResolvedValue({ error: null }),
    },
  },
}))

import { supabase } from '../../api/supabase'

const session = { access_token: 'abc123', user: { email: 'me@example.com' } } as Session

function TestConsumer() {
  const { token, email, isLoading, logout } = useAuth()
  if (isLoading) return <div>loading</div>
  return (
    <button onClick={logout}>
      {token ?? 'no-token'} {email ?? 'no-email'}
    </button>
  )
}

function renderProvider() {
  return render(
    <AuthProvider>
      <TestConsumer />
    </AuthProvider>,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
  listener = null
})

describe('AuthProvider', () => {
  it('shows loading until Supabase reports the stored session', () => {
    renderProvider()
    expect(screen.getByText('loading')).toBeInTheDocument()
  })

  it('exposes the session token and email', () => {
    renderProvider()
    act(() => listener!('INITIAL_SESSION', session))
    expect(screen.getByText('abc123 me@example.com')).toBeInTheDocument()
  })

  it('has no token when signed out', () => {
    renderProvider()
    act(() => listener!('INITIAL_SESSION', null))
    expect(screen.getByText('no-token no-email')).toBeInTheDocument()
  })

  it('signs out locally on logout', () => {
    renderProvider()
    act(() => listener!('INITIAL_SESSION', session))
    act(() => screen.getByRole('button').click())
    expect(supabase.auth.signOut).toHaveBeenCalledWith({ scope: 'local' })
  })

  it('unsubscribes on unmount', () => {
    renderProvider().unmount()
    expect(unsubscribe).toHaveBeenCalled()
  })

  it('throws when useAuth is used outside AuthProvider', () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    expect(() => render(<TestConsumer />)).toThrow('useAuth must be used inside AuthProvider')
  })
})
