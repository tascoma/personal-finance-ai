import { get, post, del } from './client'

export interface Term {
  id: string
  kind: 'name' | 'number'
  display: string
  source: 'user' | 'detected'
  created_at: string
}

export function listTerms(): Promise<Term[]> {
  return get<Term[]>('/terms')
}

export function createTerm(term: string): Promise<Term> {
  return post<Term>('/terms', { term })
}

export function deleteTerm(id: string): Promise<void> {
  return del<void>(`/terms/${id}`)
}
