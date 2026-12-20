import { describe, it, expect } from 'vitest'
import { canOpen, stepIndex, CLOSE_STEPS } from '../closeSteps'
import type { CloseState, CloseStepKey } from '../../types'

function state(current: CloseStepKey, done: CloseStepKey[] = []): CloseState {
  return {
    period: { period_id: 'p', period_start: '2026-11-01', period_end: '2026-11-30', status: 'open', closed_at: null, created_at: '' },
    current_step: current,
    steps: CLOSE_STEPS.map((s) => ({ key: s.key, done: done.includes(s.key), blocked_reason: null })),
    suggested_balances: [],
  }
}

describe('close steps', () => {
  it('orders steps as the backend does', () => {
    expect(CLOSE_STEPS.map((s) => s.key)).toEqual(['ingest', 'review', 'post', 'balances', 'reconcile', 'close'])
    expect(stepIndex('reconcile')).toBe(4)
  })

  it('opens the current step and every step before it', () => {
    const s = state('post', ['ingest', 'review'])
    expect(canOpen(s, 'ingest')).toBe(true)
    expect(canOpen(s, 'post')).toBe(true)
    expect(canOpen(s, 'reconcile')).toBe(false)
    expect(canOpen(s, 'close')).toBe(false)
  })

  it('opens a later step that is already done', () => {
    const s = state('review', ['ingest', 'balances'])
    expect(canOpen(s, 'balances')).toBe(true)
    expect(canOpen(s, 'post')).toBe(false)
  })
})
