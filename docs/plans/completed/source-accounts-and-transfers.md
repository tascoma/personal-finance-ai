# Source accounts and transfers

**Status:** done. Steps 1–4 are in `main` (#87–#90), checked on local and staging, and on prod since 2026-12-21 (`22643e2`, migration `d8e1f3a7b2c4`). Comes out of [agent evals](../agent-evals.md) step 3 (the router eval).

## Goal

Every document sets up its journal entries the same way, and money that shows up in two documents is booked once.

- **One rule for the source account.** The source account is the fixed side of every entry a document makes: credit the Mastercard for a card statement, Checking for a bank statement, the deposit account for a paystub's net pay, the paying account for a mortgage. Today the router (an AI) guesses it from the file, with a different instruction per type and a special rule in code for mortgages. Your books already know the answer: it's the account last month's document of the same type used.
- **Transfers booked once.** A paystub's net pay, a mortgage payment and a card payment each show up again on the bank statement. Today only exact repeats (same date, description and amount) are caught, so these get booked twice unless you take them out of the file by hand, which you have been doing ("Raw" and "Transformed" copies in the source folder). Expenses paid straight from the bank (electricity, Venmo, Coinbase, Edward Jones) must still be booked.

## Where we are

Measured on the local copy of prod, 2026-12-21.

**Source accounts.** All 41 documents from January to November used one account per type: every card statement went to the Mastercard (200101); every bank statement, paystub and mortgage statement went to Checking (100101). The router eval (11 months × 3 runs): every model got the type right on all 41 documents. The misses were all on the source account, and all of them were blanks, never a wrong account: the January–May bank exports (`export_2026….csv`) don't name the bank, and February's mortgage was the first one, with nothing earlier to copy.

| Model | Type and account right | Left blank (of 123) |
|---|---|---|
| Gemini 3.5 Flash-Lite | 100.0% | 0 |
| Gemini 3.1 Flash-Lite | 97.6% | 3 |
| GPT-5.4 Mini | 95.9% | 5 |
| GPT-6.1 Terra | 92.7% | 9 |
| Claude Haiku 5.5 (router today) | 89.4% | 13 |
| GPT-6 Luna | 89.4% | 13 |

**Transfers.** No bank row for payroll, the Newrez payment or the card payment has ever been posted. The card's own payment row ("INTERNET PAYMENT THANK YOU") was posted against Checking 11 times. December's uploads, not yet posted, line up exactly:

| Bank row | Matches | Days apart |
|---|---|---|
| Payroll +$2,784.77 (Nov 5) | Paystub net pay $2,784.77 (Nov 5) | 0 |
| Payroll +$2,784.77 (Nov 19) | Paystub net pay $2,784.77 (Nov 19) | 0 |
| Newrez −$2,313.56 (Nov 3) | Mortgage statement total: interest $1,713.47 + escrow $322.97 + principal $277.12 (Nov 4) | 1 |
| Card payment −$1,265.63 (Nov 6) | Card statement payment +$1,265.63 (Nov 5) | 1 |
| Edward Jones, electricity, Venmo, Coinbase | Nothing | n/a: booked as usual |

## Decisions

### The source account comes from your books first, the router second
After the router names a document's type:
1. **If every earlier document of that type used one account, use it.** The same idea as history matching for transactions (`History.single_account`). Your four document types all resolve this way.
2. **Otherwise, the router's answer.** That's a type you've never uploaded, or one that has used several accounts (a second credit card, told apart by its last-4).
3. **A guard on the account type.** A bank statement, paystub or mortgage statement must land on an asset account; a card statement on a liability. Anything else is left blank for you to pick, never posted on a guess. This replaces the mortgage-only rule (`settle_mortgage_source`) with one rule for all types.

Only earlier periods count, so a mistake this month can't feed itself, and the eval can replay a month without seeing the future. Fixing a blank or wrong account once makes it the answer from then on.

The router still decides the **type**, which it gets right, and still proposes an account, used only in case 2. Its model stays Haiku: with the books answering first, the router's account guess matters only for new kinds of document.

### The bank row is the copy that's matched
In every case the bank statement's row is the second copy, and the other document's entry stands:

| Other document | Its entry already books | Bank row is matched when |
|---|---|---|
| Paystub | Net pay debited to Checking | A deposit equals a net-pay line |
| Mortgage statement | The payment credited to Checking | A withdrawal equals the statement's total (all its lines) |
| Card statement | Its payment row, Debit Mastercard / Credit Checking (as you've always posted it) | A withdrawal equals a payment (a positive row) on the card |

Conditions for every match: same month, the other document's source account (for a card, the bank account the payment comes from) is the bank statement's account, the amounts are equal to the cent, and the dates are at most **5 days** apart. Pairing is one-to-one and takes the nearest date first: two paychecks of the same amount each get their own deposit.

Matching is code, not AI, and runs after parsing and before classifying, so the classifier never sees a matched row. It runs over the whole month on each ingest, so the order you upload documents in doesn't matter.

### Matched, not deleted
A matched bank row stays in the month, marked as the copy of the row it matched (a new `raw_transactions.matched_txn_id`, which posting already skips through `is_duplicate`). Review shows it in its own group with what it matched ("Payroll +$2,784.77 = paystub net pay, Nov 5"), and one click unmatches it, after which it's classified and posted like any other row. Nothing disappears without your seeing it.

You can then upload the bank's export as it comes, without editing it first.

### Not covered
- **Transfers between your own accounts that no other document records** (a Venmo cashout, a transfer to Edward Jones): they're real money movements, booked as usual.
- **A payment split across two bank rows**, or a mortgage paid partly from two accounts: it won't match, so it's booked from both documents and shows up in review as a double. Unmatching and matching by hand is a later step, if it ever happens.

## Steps

Each step is one PR.

1. [x] **Source accounts from the books.** In `services/route.py`: the per-type lookup, the account-type guard, replacing `settle_mortgage_source`. The router's instructions describe the account as a proposal. The router eval scores the new rule; the expected result is every January–November document right.
   **Done 2026-12-21** (`route.sources_from_books`, `route.settle_source`). Router eval, Haiku, 11 months × 3: type 100%, type and account 95.1% (was 89.4%), no wrong accounts. The 6 misses are the first document of a type, with nothing earlier to copy: January's bank export (the first month) and February's mortgage (the first one). Both are left blank for review, which is the rule working. Once you've picked the account, the books answer from then on.
2. [x] **Transfer matching.** Migration for `matched_txn_id`; a `services/transfers.py` that pairs rows; called from `close.ingest` (and reparse) before classifying. Tests for each case, the 5-day window, one-to-one pairing and upload order.
   **Done 2026-12-21** (`services/transfers.py`, migration `d8e1f3a7b2c4`). Posting, classifying and counts skip a matched row through `RawTransaction.is_copy` (an exact repeat or a match), not `is_duplicate`. If the matched row is deleted (a reparse), the bank row is freed (`ON DELETE SET NULL`) and matched again. `match_declined` is added now for step 3's unmatch. A card payment row has no account until it's classified, so before that it can match any bank account. Dry run on December (local, rolled back): payroll ×2 and the card payment matched. The mortgage matched too once its source account was Checking: on local it was ingested before step 1 and is still on the loan (210102), so it needs a reparse.
3. [x] **Review.** The matched group and the unmatch action, on the web.
   **Done 2026-12-21.** Review has a Matched tab, shown when a row is matched: each bank row and what it's the same as ("paystub net pay, Nov 5"), and Unmatch (`POST /periods/{id}/transactions/{txn}/unmatch`), which puts the row back where it was (to review or approved) and sets `match_declined` so it's never matched again. The upload log says how many bank rows were matched.
4. [x] **Check.** December on local: the four transfers matched, the other bank rows classified, the month balances. Then staging, with an unedited bank export.
   **Local done 2026-12-21**, with November's documents uploaded again into December: every type and source account right, the four transfers matched, and a trial posting (rolled back) balanced, with Checking moving by exactly the bank export's total. It turned up two bugs:
   - **The paystub didn't balance (#89).** `CO STK CONT`, stock the employer pays for, is printed as an earning and as a deduction, and the extractor kept only the deduction. It now keeps both and checks that the lines add up to net pay: one retry, then the net pay row is flagged. `paystub_mapping` is matched by side: income accounts take earnings, every other account takes deductions and taxes. HSA contributions map to HSA – Investments. All 11 posted paystubs, replayed 3 times on Haiku, match what was posted.
   - **Matched rows held up the review step.** They were counted as rows to review but aren't on that tab, so approving one by one never finished the step, and Reject all deleted them. Counts leave copies out now, and Reject all keeps them.

   **Staging done 2026-12-21**, with the bank's export as it downloads: the same result. The accounts that differ from what November was posted to (5 rows) were all flagged for review.

Released to prod 2026-12-21 with masking, evals and Terra. The `HSA CONTR *` mapping moved from HSA – Cash to HSA – Investments on staging and prod (the seed leaves existing accounts alone). The first real month closed on prod is December 2026: the first time prod's classifier calls OpenAI.

## How we'll know it works

- The router eval gets every January–November document right with Haiku, except the first of each type, which is left blank (95.1%, step 1).
- December's bank export, uploaded as it comes, books payroll, the mortgage and the card payment once, and everything else on it once.
- No hand-edited files in the source folder from January on.
