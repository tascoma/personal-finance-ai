import { get, post, del } from './client'

export interface Term {
  id: string
  kind: 'name' | 'number' | 'alias'
  display: string
  // What the AI sees instead of the name; only for aliases.
  alias: string | null
  source: 'user' | 'detected'
  created_at: string
}

export function listTerms(): Promise<Term[]> {
  return get<Term[]>('/terms')
}

export function createTerm(term: string): Promise<Term> {
  return post<Term>('/terms', { term })
}

export function createAlias(name: string, alias: string): Promise<Term> {
  return post<Term>('/terms/aliases', { name, alias })
}

export function deleteTerm(id: string): Promise<void> {
  return del<void>(`/terms/${id}`)
}
