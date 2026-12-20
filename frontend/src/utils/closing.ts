import type { TempAccountLine, TempAccountPreview } from '../types'

export interface ClosingRow {
  name: string
  debit: number
  credit: number
}

const NET_INCOME = '300103 · Current Period Net Income'
const NET_WORTH = '300102 · Prior Period Net Worth'

/**
 * The line that closes one income or expense account, as `post_closing_entries`
 * posts it: against the account's normal side, flipped when its balance is reversed
 * (an unrealized loss on a credit-normal income account is credited, not debited).
 */
function closingLine(a: TempAccountLine): ClosingRow {
  const balance = parseFloat(a.period_balance)
  const amount = Math.abs(balance)
  // Credit-normal income closes with a debit; expense and contra-income with a credit.
  const closesWithDebit = a.account_type === 'Income' && a.normal_balance === 'credit'
  const debit = closesWithDebit === balance > 0
  return { name: `${a.account_code} · ${a.account_name}`, debit: debit ? amount : 0, credit: debit ? 0 : amount }
}

/** The one closing entry: every income and expense account, then the net to 300103. */
export function closingEntryRows(t: TempAccountPreview): ClosingRow[] {
  const rows = [...t.income_accounts, ...t.expense_accounts]
    .filter((a) => parseFloat(a.period_balance) !== 0)
    .map(closingLine)
  const net = parseFloat(t.net_income)
  if (net !== 0) rows.push({ name: NET_INCOME, debit: net < 0 ? -net : 0, credit: net > 0 ? net : 0 })
  return rows
}

/** The rollup of `net` (positive = income) from 300103 into net worth. */
export function rollupRows(net: number): ClosingRow[] {
  const amount = Math.abs(net)
  return net >= 0
    ? [{ name: NET_INCOME, debit: amount, credit: 0 }, { name: NET_WORTH, debit: 0, credit: amount }]
    : [{ name: NET_WORTH, debit: amount, credit: 0 }, { name: NET_INCOME, debit: 0, credit: amount }]
}
