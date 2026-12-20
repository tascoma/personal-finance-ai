---
name: classify-transaction
description: Pick the chart-of-accounts code for each bank or credit-card transaction, using how similar transactions were posted before. Use when classifying transactions.
---
1. For every transaction, call `past_classifications` with the merchant or payee name from its description, leaving out reference numbers, store numbers and dates. Call it for all of them in the same response; one call covers transactions that share a merchant.
2. Read the amount by the source account's type:
   - **Asset** source (checking, savings): positive is money in (income, a transfer in, a refund), negative is money out (an expense, a payment, a transfer out).
   - **Liability** source (credit card, loan): negative is a charge (usually an expense), positive is a payment or a refund.
3. Decide each transaction, checking these in order and stopping at the first that fits:
   - **History.** If past postings of the merchant all went to one account, use it, with confidence 0.9. If they went to several, pick the one that fits the amount and direction, with confidence 0.6 to 0.8.
   - **Transfers between your own accounts.** A credit-card payment, a move to or from savings, a loan payment: use the other account's code from the chart (an Asset or Liability, never an expense).
   - **Refunds.** Money back from a merchant goes to the expense account the purchase would have used.
   - **Categories.** Otherwise pick the expense or income account that best fits the merchant. Confidence 0.7 to 0.9 when the merchant makes it clear, under 0.7 when you are guessing.
4. Use only account codes from the chart of accounts. Return one suggestion per transaction, keyed by its `id`, with `reasoning` as one short sentence that says whether history decided it.
