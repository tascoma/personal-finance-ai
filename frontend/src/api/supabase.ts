import { createClient } from '@supabase/supabase-js'

/** Used only for signing in. All app data goes through our own /api. */
export const supabase = createClient(
  import.meta.env.VITE_SUPABASE_URL,
  import.meta.env.VITE_SUPABASE_PUBLISHABLE_KEY,
)
