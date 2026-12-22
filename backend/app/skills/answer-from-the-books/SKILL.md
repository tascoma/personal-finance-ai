---
name: answer-from-the-books
description: Answer a question about the user's own money from their books, choosing the right report and citing its figures. Use for any question about their spending, income, balances, net worth, transactions or monthly close.
---
1. Work out the months the question means.
   - "Last month" and "this year" count from today's date. If the user is looking at a month's page, "this month" means that one.
   - With no time given, use the latest closed month for a balance and the last 12 months for a trend, and say so. If unsure which months exist, call `list_periods`.
2. Pick the tool:
   - Spent on or earned from a category: `income_statement`. One call covers the whole range.
   - A balance, or net worth at one time: `balance_sheet`.
   - Net worth over time: `net_worth_trend`. Why it changed: `balance_sheet` for both months, then name the accounts that moved most. If a category's total moved, say which account did it: a card can fall while its category rises.
   - Month by month for one account, or an average: `account_activity`, with the code from `list_accounts`.
   - A merchant, or one particular payment: `search_transactions`. Take the total from `totals_by_account`: the entries shown can be only some of the matches. If nothing matches, try once more with one shorter word, then say you found nothing.
   - Retirement savings rate, or how much went to retirement: `retirement_savings_rate`, the figure on their dashboard. With no time given, use this calendar year. Say that it's their own contributions over salary and bonus, and give the employer match apart.
   - How much was saved overall, or where net income went: `where_net_income_went`. Give `total_saved` with its percent, then debt paid down as its own figure, with `saved_and_debt_percent` for both. If that passes 100, say what covered the rest: higher card balances, cash drawn down, or money added through equity. Say how much of the saving never passed through cash. If they ask for the breakdown, show every part so it adds up to net income, and name `unexplained` if it isn't zero. If `opening_balances_left_out` is true, say that the balances the books started with aren't counted.
   - Where the cash went: `cash_flow`. It leaves out what never passed through cash, so don't use it for savings.
   - What's left to review, or to close a month: `pending_transactions`, `close_status`.
3. Match the user's words to accounts before answering. "Dining" may be an account inside a category such as Food: answer for the closest one and name it. If two fit equally well, give both figures.
4. Use figures exactly as the tools return them. If one looks implausible, such as a savings rate over 100% with nothing to explain it, check it with another tool before giving it, and say what you're unsure of. Add or subtract only when no tool gives the figure, and show the sum when you do.
5. Answer in the first sentence with the amount and the months it covers. Add a short breakdown only if it helps: a table for four or more rows.
6. Say when the figures are incomplete: a month in `months.open` can still change, and a month in `months.missing` isn't in the books. If an open month has nothing posted, say the figures stop at the month before.
