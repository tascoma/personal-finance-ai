import { describe, it, expect } from 'vitest'
import { closingEntryRows, rollupRows } from '../closing'
import type { TempAccountLine, TempAccountPreview } from '../../types'

function acct(code: number, type: 'Income' | 'Expense', balance: string, normal = type === 'Income' ? 'credit' : 'debit'): TempAccountLine {
  return { account_code: code, account_name: `A${code}`, account_type: type, sub_category: '', normal_balance: normal, period_balance: balance }
}

function preview(income: TempAccountLine[], expense: TempAccountLine[], net: string): TempAccountPreview {
  return { income_accounts: income, expense_accounts: expense, total_income: '0', total_expenses: '0', net_income: net, closing_posted: false }
}

describe('closing entry preview', () => {
  it('debits income, credits expense and credits the net income', () => {
    const rows = closingEntryRows(preview([acct(400101, 'Income', '100')], [acct(520101, 'Expense', '40')], '60'))
    expect(rows).toEqual([
      { name: '400101 · A400101', debit: 100, credit: 0 },
      { name: '520101 · A520101', debit: 0, credit: 40 },
      { name: '300103 · Current Period Net Income', debit: 0, credit: 60 },
    ])
  })

  it('credits an income account with a loss and debits a net loss', () => {
    // November 2026: an unrealized market loss on a credit-normal income account.
    const rows = closingEntryRows(preview(
      [acct(400101, 'Income', '9384.62'), acct(410103, 'Income', '-6473.97')],
      [acct(520101, 'Expense', '6089.31')],
      '-3178.66',
    ))
    expect(rows[1]).toEqual({ name: '410103 · A410103', debit: 0, credit: 6473.97 })
    expect(rows[3]).toEqual({ name: '300103 · Current Period Net Income', debit: 3178.66, credit: 0 })
    const debits = rows.reduce((s, r) => s + r.debit, 0)
    const credits = rows.reduce((s, r) => s + r.credit, 0)
    expect(debits).toBeCloseTo(credits, 2)
  })

  it('closes a debit-normal contra-income account with a credit', () => {
    const rows = closingEntryRows(preview([acct(400999, 'Income', '25', 'debit')], [], '-25'))
    expect(rows[0]).toEqual({ name: '400999 · A400999', debit: 0, credit: 25 })
  })

  it('leaves out accounts with nothing to close', () => {
    expect(closingEntryRows(preview([acct(400101, 'Income', '0')], [], '0'))).toEqual([])
  })
})

describe('equity rollup preview', () => {
  it('moves net income to net worth', () => {
    expect(rollupRows(60)).toEqual([
      { name: '300103 · Current Period Net Income', debit: 60, credit: 0 },
      { name: '300102 · Prior Period Net Worth', debit: 0, credit: 60 },
    ])
  })

  it('moves a net loss out of net worth', () => {
    expect(rollupRows(-3178.66)).toEqual([
      { name: '300102 · Prior Period Net Worth', debit: 3178.66, credit: 0 },
      { name: '300103 · Current Period Net Income', debit: 0, credit: 3178.66 },
    ])
  })
})
