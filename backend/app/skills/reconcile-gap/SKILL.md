---
name: reconcile-gap
description: Find why an account's book balance differs from its stated balance, and what to do about it. Use when analyzing reconciliation gaps.
---
For each account with a gap, `gap` is the stated balance minus the computed (book) balance.

1. Call `ledger_lines`, `unposted_transactions` and `account_documents` for the account. Call them for every account in the same response.
2. Look for these causes, in this order, and keep each one the data supports:
   - **Missing or unparsed statement.** No document for the account, or one whose `parse_status` isn't `complete`, or one with no rows. A gap about the size of a whole statement's activity points here. If a document printed a `statement_balance` that differs from the stated balance, say so: one of them is likely a typo.
   - **Unposted rows.** An unposted transaction, or a few together, whose amounts add up to the gap. Staged or approved rows need posting; a rejected one may have been rejected by mistake.
   - **Duplicates.** Two ledger lines with the same date, amount and a similar description. A gap equal to one of their amounts points here. An unposted row marked `is_duplicate` is usually not a cause.
   - **Wrong sign or account.** A ledger line whose amount is half the gap was probably posted on the wrong side, or belongs to another account.
   - **Timing.** Lines dated in the last few days of the period, such as outstanding checks or deposits in transit.
   - **Stated balance typo.** A gap that is a digit swap of the balance (a multiple of 9) or a round power of ten.
3. If nothing matches, say the data doesn't show the cause. Don't invent transactions.
4. For each account, fill in:
   - `likely_causes`: the causes found, most likely first, each naming the dates and amounts behind it.
   - `suggested_actions`: concrete next steps, such as "Post the staged $54.20 Kroger row from 4/28" or "Upload the April statement for this account".
   - `severity`: `low` for timing or under $50, `high` for over $1,000 or an unexplained gap, otherwise `medium`.
5. `overall_summary`: one or two sentences across all the accounts.
