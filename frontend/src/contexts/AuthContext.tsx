import { createContext, useContext, useEffect, useState, type ReactNode } from 'react'
import type { Session } from '@supabase/supabase-js'
import { supabase } from '../api/supabase'

interface AuthState {
  token: string | null
  email: string | null
  isLoading: boolean
  logout: () => void
}

const AuthContext = createContext<AuthState | null>(null)

/** The Supabase session. Supabase keeps it in localStorage and refreshes it itself. */
export function AuthProvider({ children }: { children: ReactNode }) {
  const [session, setSession] = useState<Session | null>(null)
  const [isLoading, setIsLoading] = useState(true)

  useEffect(() => {
    // Fires once with the stored session (or none), then on every sign-in, sign-out and refresh.
    const { data } = supabase.auth.onAuthStateChange((_event, next) => {
      setSession(next)
      setIsLoading(false)
    })
    return () => data.subscription.unsubscribe()
  }, [])

  const logout = () => void supabase.auth.signOut({ scope: 'local' })

  return (
    <AuthContext.Provider
      value={{
        token: session?.access_token ?? null,
        email: session?.user.email ?? null,
        isLoading,
        logout,
      }}
    >
      {children}
    </AuthContext.Provider>
  )
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error('useAuth must be used inside AuthProvider')
  return ctx
}
