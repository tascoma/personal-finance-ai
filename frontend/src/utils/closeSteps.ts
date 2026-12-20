import type { CloseState, CloseStepKey } from '../types'

/** The wizard's steps, in the order the backend's `CloseState.steps` lists them. */
export const CLOSE_STEPS: { key: CloseStepKey; name: string; hint: string }[] = [
  { key: 'ingest', name: 'Documents', hint: 'Upload and parse statements' },
  { key: 'review', name: 'Review', hint: 'Check and approve transactions' },
  { key: 'post', name: 'Post', hint: 'Post approved transactions' },
  { key: 'balances', name: 'Balances', hint: 'Month-end stated balances' },
  { key: 'reconcile', name: 'Reconcile', hint: 'Compare books to statements' },
  { key: 'close', name: 'Close', hint: 'Closing entries and lock' },
]

export function stepIndex(key: CloseStepKey): number {
  return Math.max(0, CLOSE_STEPS.findIndex((s) => s.key === key))
}

export function stepState(state: CloseState, key: CloseStepKey) {
  return state.steps.find((s) => s.key === key)
}

/**
 * A step can be opened when it's done or the month has reached it. Steps past the
 * current one are disabled until every step before them is done.
 */
export function canOpen(state: CloseState, key: CloseStepKey): boolean {
  return (stepState(state, key)?.done ?? false) || stepIndex(key) <= stepIndex(state.current_step)
}
