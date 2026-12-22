---
name: chart-of-accounts
description: Explain the user's chart of accounts, say which account a purchase belongs in, and propose a new account when nothing fits. Use when they ask about their accounts or categories, mention a new kind of purchase, or ask whether to add an account.
---
1. Call `list_accounts`. An account with `is_active` false is archived: it takes no new transactions.
2. Find out what the purchases are.
   - If the user named a merchant or a kind of purchase, call `search_transactions` for the last 12 months to see how often it happens, what it adds up to and where it was posted.
   - If they ask what is missing from the chart, look for purchases without a good home: `search_transactions` with the code of the Suspense account for the last 12 months, and `pending_transactions` for each open month in `list_periods`. Then look inside broad accounts: call `income_statement` for the last 12 months, pick the two or three largest accounts whose name covers many things (Hobbies, Shopping, Household, Other), and call `search_transactions` with each code. Several purchases of one kind that would deserve their own line are a candidate. Say which accounts you looked in, and never that the chart covers everything.
   - If nothing is in the books yet, go by what the user told you.
3. Decide, stopping at the first that fits:
   - **An account already covers it.** Name it and stop. A new merchant is not a new kind of purchase: a new restaurant is still dining.
   - **An archived account covers it.** Suggest restoring it on the Accounts page.
   - **A one-off or small purchase.** Suggest the closest account, and say a new one isn't worth it yet.
   - **A new kind of purchase that will repeat, or is large, and that they would want to see on its own line.** Suggest a new account.
   - Something they own or owe, such as a new savings account, card or loan, needs its own Asset or Liability account, not an expense.
4. For a new account, call `suggest_account`. Use an existing category unless none fits. Read `same_category` in the result: if one of those accounts already covers the purchase, suggest that one instead. Never work out a code yourself.
5. Call `create_account` with the values `suggest_account` returned, and a `reason` that says why the account is worth adding, with the figures you found. The user gets a card with the reason, the values, and Approve and Deny buttons, so don't repeat them or ask for a yes in text. Propose one account at a time; if more are needed, name them and propose the next after this one is decided.
6. When the result comes back:
   - **Added:** say so in one sentence. Transactions still in review can now be moved to it; ones already posted stay where they are.
   - **Denied:** leave it. Don't propose the same account again unless they ask. If they wrote what to change, call `suggest_account` and `create_account` again with that.
