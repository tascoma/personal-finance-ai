# Plaid

**Status:** planned. An earlier attempt (linking and balances only, Nov 2026) is on the local `dev` branch, commit `e40b397`, never merged.

## Goal

Bank and card transactions arrive on their own instead of as exported CSVs, and their balances fill in the Balances step.

- **Link each bank once** through Plaid Link, from the Accounts page.
- **Transactions sync into the close.** The Documents step gets a "Sync" button next to Upload; synced rows flow through history match, the classifier, review and posting exactly like uploaded rows.
- **Balances arrive filled in.** Plaid's balance for each linked account becomes a suggestion in the Balances step. Today the bank's exports leave `Balance` empty, so only the mortgage supplies one.

## Decisions

### Salvage `e40b397`, rewrite to today's patterns
The old commit has the parts worth keeping: `plaid_items` / `plaid_accounts` tables, Fernet-encrypted access tokens, the SDK calls run through `asyncio.to_thread`, a `PlaidNotConfiguredError` that routes map to 503, `PlaidConnectButton` and tests. It predates `get_settings()`, the services-flush rule, Supabase Auth and the close workflow, so it's a reference, not a merge. Rebuild it in small PRs following [backend.md](../backend.md), then delete the `dev` branch.

### One source per account
An account is fed either by Plaid or by uploads, chosen on the account (`plaid_accounts.account_code` links a Plaid account to a chart account). Plaid's descriptions differ from the bank's CSV, so dedup can't match the two, and feeding both would double-count. Accounts without a Plaid link keep using uploads; paystubs and the mortgage stay uploads.

### Synced rows look like uploaded rows
- **One synthetic document per linked account per period** (`document_type` = the account's statement type, `source = 'plaid'`, no file). Every existing step (`raw_transactions.document_id`, posting, `account_documents`, the reconcile analyzer) then works unchanged.
- **`/transactions/sync` with a cursor per item.** Only posted transactions are staged; pending ones are skipped, as the CSV mapper skips them. Each transaction's Plaid id is stored so a re-sync never adds it twice.
- **Signs follow the ledger.** Plaid reports outflows as positive; the sync flips them to the app's signed amounts, tested per account type.
- **Plaid's merchant name and category go to the classifier as hints**, scrubbed like any description. The classifier still decides, and history match still comes first.

### Changes after posting need you
A synced transaction that Plaid later modifies or removes is never changed silently. If it isn't posted yet, the staged row is updated or dropped. If it's posted, the period's close state shows it ("2 synced transactions changed at the bank") for you to fix, the same propose-then-approve rule as market adjustments.

### Sync on demand first
The Sync button pulls everything since the last cursor. No webhooks at first: the app is single-user and the close is monthly. Webhooks (and a daily background sync) can come later if waiting for a click is annoying.

### Secrets
`PLAID_CLIENT_ID`, `PLAID_SECRET`, `PLAID_ENV` and `PLAID_TOKEN_ENCRYPTION_KEY` as `SecretStr` settings, set on Render, documented in `.env.example`. Access tokens are stored encrypted and never returned to a client or logged. Losing the encryption key means relinking.

### Sandbox, then production
Build and test against Plaid's sandbox. Production needs Plaid to approve the app and costs per linked item; that application can start in parallel with step 1 (see Open questions).

## Steps

Each step is one PR, checked on staging before the next.

1. **Linking.** Settings, `plaid_items` / `plaid_accounts` (migration), `services/plaid.py`, link-token and public-token routes, the Connect button on the Accounts page, and linking each Plaid account to a chart account. Sandbox only. Tests with the SDK stubbed.
2. **Balances.** `/accounts/balance/get` for linked accounts; the Balances step suggests them (source `plaid`), ahead of statements and carry-forward.
3. **Transaction sync.** The synthetic document, `/transactions/sync` with cursors, sign handling, pending skipped, Plaid ids for dedup, the Sync button in the Documents step, then history match and the classifier as for uploads.
4. **Modified and removed transactions.** Staged rows follow Plaid; posted ones are reported in the close state.
5. **Production.** Production keys on Render, link the real banks, close one month from Plaid on staging, compare with the same month from CSVs.

## How we'll know it works

- A month's bank and card rows arrive with one click, none twice, none pending, with the same signs as the CSV path.
- A synced month closes to the same balances as the same month closed from CSVs.
- The Balances step arrives with the bank and card balances filled in.
- A transaction changed at the bank after posting shows up in the close state and nothing changes until you act.
- No access token appears in a response, a log line or a trace.

## Open questions

- **Production access and cost.** Is Plaid production (approval and per-item price) worth it for 3–4 personal accounts, versus staying on CSV exports? Decide before step 5; steps 1–4 are useful only if the answer is yes.
- **Which institutions.** Check that Plaid supports each bank and card you use before linking work starts.

## Left to do

- [ ] 1. Linking (sandbox)
- [ ] 2. Balances suggested in the Balances step
- [ ] 3. Transaction sync into the close
- [ ] 4. Modified and removed transactions
- [ ] 5. Production keys and a month closed from Plaid
