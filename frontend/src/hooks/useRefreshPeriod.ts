import { useQueryClient } from '@tanstack/react-query'

/**
 * Refetch everything loaded for one period (`['period' | 'close' | 'journal' | 'reconcile', id]`),
 * so an edit in any panel moves the close state on too.
 */
export function useRefreshPeriod(periodId: string) {
  const qc = useQueryClient()
  return () => qc.invalidateQueries({ predicate: (q) => q.queryKey[1] === periodId })
}
