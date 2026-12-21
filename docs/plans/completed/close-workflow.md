# Close workflow

**Status:** done. Steps 0–7 are in `main` (#61–#76) and on prod since 2026-12-20 (`493a577`, migration `bac4841f9b88`). November 2026 was closed again from its original files on staging and matched prod (see step 7). The fixes it turned up are in the follow-up PRs listed there.

## Goal

Four outcomes:

1. **A smoother close for the user.** One screen, the wizard, takes a month from uploaded documents to closed. Each step is one click and one API call; it finishes or changes nothing and says why. Reloading, or opening the month on another device, lands on the same step.
2. **Simpler `services/`.** No dead code, one way to do each thing, and services that do one job and leave the commit to their caller.
3. **`app/workflows/close.py`.** The backend owns the close: what step a month is on, what's blocking it, and the order of steps. The frontend shows what the backend reports.
4. **Agents that save the user work.** Tools and skills where they cut review and typing: the classifier learns from what you've posted before, statements fill in the balances they print, and reconciliation explains gaps without being asked.

## Where we are

**Two interfaces for one close.** The wizard (`CloseWizardPage.tsx`, 999 lines) and the Period detail + Journal + Reconcile pages (621 + 515 + 328) both run the close. They call the same endpoints through separate code, each with its own status buttons. `PeriodStepper` and `WorkflowHint` explain where you are, on the Periods list, Period detail, Journal and Reconcile pages. Fixes have to be made twice.

**A status that duplicates the data.** The lifecycle is `open → pending_review → pending_close → closed`, but:
- `pending_review` enables nothing; it blocks parsing and manual transactions (`parse.py:150`, `transaction.py:44`).
- Posting requires `pending_close` (`journal.py:614`), so the wizard sets the status twice before it can post (`CloseWizardPage.tsx:143-151`). A failure in between leaves the month half-moved.
- iOS and the reports only check `closed` (`Period.swift` keeps `status` as a plain string).

Where a month really is lives in the data already: pending documents, staged / approved / posted transactions, stated balances, the reconciliation run, closing entries.

**Steps that aren't atomic.** Closing is three calls from the browser (`CloseWizardPage.tsx:251-258`: closing entries, equity rollup, then status `closed`), and each service commits on its own. There are 40 `db.commit()` calls across 12 service files.

**Duplicated or dead paths in `services/`.**
- Four ways to parse: `/documents/{id}/parse`, `/periods/{id}/parse` (no caller; `parseAllDocuments` in `api/periods.ts` is never used), `/orchestrate-parse` (Period detail page) and `/orchestrate-parse/stream` (wizard).
- "Parse, then classify if it's a bank or card statement" is written twice (`orchestrate.py`, `document.parse_and_classify`), and the wizard's Classify step can run it a third time through `/classify`.
- The `review_queue` table is never written by the app, only deleted from in five places (and seeded in two tests). It's empty on prod. Reconciliation status `adjusted` is never set (only `StatusBadge` knows it). `parse.parse_period` and `period.parse_all_documents` serve only the uncalled route. `parse.suggest_for_statement_txn` is a stub that always returns nothing. `reconciliation.create_unrealized_gl_entry` is called only by tests; `post_unrealized_gl_targeted` does the same job.
- `*_checked` wrappers (`journal.post_period_checked`, `delete_entry_checked`) exist only to add a status guard.

**Wasted work in the document lifecycle.** Upload → router preview → extraction → classify → reconciliation analysis does the same work more than once:
- Every file is downloaded from storage **and decoded** (pdfplumber, CSV/XLSX rows) twice: for the router's preview (`orchestrate._build_digest`) and again to parse it (`parse._extract_transactions`). The second pass exists only because the router was added on top of a `parse_document` written to stand alone.
- The chart of accounts is loaded separately for the router, for every PDF's keep terms (`parse.account_keep_terms`) and for the classifier. `suggest_for_paystub_line` queries the mapped accounts again for every paystub line (about 30 queries per paystub).
- Five places each do their own "scrub before the LLM" (`_pdf_text_for_llm`, `_build_digest`, `_build_schema_prompt`, `_format_txn_inputs`, `account_activity._scrub_for_account`), each checking `scrub_before_llm` and choosing its own options.
- Model calls run one after another: each document's extraction, then each classifier batch of 25.
- `reconciliation.compute_account_balances` runs two or three times per reconcile (`run_reconciliation`, `build_account_gaps`, `build_page`), and `period.get_period_detail` counts `raw_transactions` with five separate queries.

**Errors the close can make today.**
- **Reparsing a posted document double-counts it.** `parse_document` deletes all of the document's rows, posted ones included, but leaves their journal entries (`parse.py:156-164`), and `/documents/{id}/parse` doesn't check. Reparsing an opening-balances document adds a second opening entry the same way.
- **Posting skips rows without saying so.** `journal.post_period` logs a warning and moves on when a row can't post (no source account, unbalanced paystub). The rows stay `approved` and the user isn't told why.

**What prod looks like** (2026-12-20): 12 periods, all `closed`; 180 reconciliation rows, all `reconciled`; 191 stated balances (about 16 a month, all typed). Bank and card statements are all CSV or XLSX exports (21 CSV, 1 XLSX); the PDFs are 11 paystubs and 8 mortgage statements. The PDF statement extractor hasn't been used on prod.

From the local copy of prod (identical as of 2026-12-19), the 11 closed months:
- **Unrealized G/L:** 6–7 entries every month, one per investment or retirement account (7 accounts), each a separate click.
- **Stated balances:** 43 of 172 equal the month before, and every one of those accounts had no activity that month: 120101 (10 of 10 months), 100201 (10 of 10), 210101 (9 of 10), 100103 (7 of 10) and a few others.
- **Repeat merchants:** of 753 posted bank and card rows, 499 had a description posted in an earlier month. When every earlier posting used the same account (338 rows), that account was right 320 times (95%). When earlier postings disagreed (161 rows), the most recent was right 71 times (44%). The misses with a consistent history are mostly Walmart and Sam's Club split between grocery and household.
- **Routing:** with digits removed, each filename pattern has always meant one document type and source account (`export_#.csv` 6 of 6, `accounthistory.csv` 5 of 5, `credit card - #….csv` 8 of 8). Paystubs differ only by month name.
- **Bank CSVs carry a balance:** both Bank OZK layouts (see `statement_mapper.py`) have a `Balance` column.

## Decisions

### Scrubbing: detection first, private terms second

Two lines of defence before any text reaches a model:

1. **Deterministic detection (first line).** `scrub.py` finds as much as it can on its own, with no configuration.
2. **Private terms (second line).** A list of literal names and numbers for whatever detection misses, plus what detection learns.

**Where detection stands.** It already catches card numbers (Luhn), SSNs, labelled account numbers, any number of 9+ digits, emails, phones, street and city/state/ZIP lines, P.O. boxes, URLs, and names after P2P rails (VENMO, ZELLE…). It misses the account holder's name and unlabelled 6–8 digit account, member or loan numbers. Today the second line is the `PII_IDENTITY_TERMS` env var, which fails silently (unset on prod, so names reach the model there), is set by hand per environment, can't be read back through the Render MCP, needs a redeploy to change and can't hold a comma.

**First line: new rules**, positional like the P2P-rail rule:
- **Labelled names:** "Name", "Employee (Name)", "Account Holder", "Borrower", "Co-Borrower", "Cardholder", "Pay to the order of", followed by 1–4 name-shaped words on the same line → `[NAME]`.
- **The name above an address:** a line of 2–4 words with no digits directly above a street-address line → `[NAME]`.
- **More as the coverage check finds them** (below), e.g. short-number labels like "CHK" or "Member".

**How we judge the first line: a coverage check.** `scripts/check_scrub.py` runs the scrubber locally over real documents exactly as each LLM boundary would: the 14 files in staging storage (the other 28 of prod's 42 were never re-uploaded), plus a local folder of originals you point it at (e.g. from OneDrive), so every kind of document is covered. It then lists what survived that could be personal: name-shaped word runs and digit runs of 6+. It prints to the terminal only; nothing is written or sent. Rules are added until that list holds only merchants, payroll labels, institutions and amounts, and no rule redacts an amount, date, merchant or account name. The script stays, for re-checking after any scrubber change.

**Second line: private terms in a table**
- **Table** `pii_terms (term text primary key, kind text, source text, created_at)`:
  - `kind`: `name` (names and street addresses → `[NAME]`) or `number` (account, member and loan numbers → `[ACCT ••1234]`; the last 4 stay because the router matches on them. Digits match with optional spaces or dashes, never inside a longer number, before the generic long-number rule).
  - `source`: `user` or `detected`.
  - RLS on and anon access revoked like the other tables. The migration never holds values: migrations are committed.
- **No card numbers.** A Luhn-valid 13–19 digit value is refused with the reason: Luhn already catches every real card number, and storing one would put cardholder data in the database (PCI). Number terms are shown masked (`••1234`).
- **Learning.** A value caught by a labelled rule (labelled names, labelled account numbers of 8 digits or fewer) is certain, so it's worth catching everywhere. `ScrubReport` gains `detected` (kept out of `summary()`, never logged); ingest saves those values with `source='detected'`, and from then on unlabelled mentions are caught too ("TRANSFER FROM JOHN DOE", a short number in a memo). A value that equals or contains an account name isn't saved.
- **`scrub.py` stays free of DB and network.** `_scrub` takes `redact_terms=` beside `keep_terms=`; callers load both and pass them in. `pii_identity_terms`, `pii_identity_term_list` and `PII_IDENTITY_TERMS` (settings, `render.yaml`, `.env.example`) go.
- **Editing:** a "Private terms" list on the Accounts page, showing which terms you added and which were detected, with delete; `GET`, `POST` and `DELETE /pii-terms`.
- **No empty-list warning.** With detection first, an empty list isn't a hole.
- **Values:** no copy script: the env var can't be read back from Render and isn't set locally. Every environment starts with what detection learns plus anything you add on the Accounts page. The prod→staging refresh carries them after that. (Built as the `terms` table, not `pii_terms`: it covers PII and PCI.)

### Period status: `open` and `closed` only
- `pending_review` and `pending_close` are removed. A migration maps them to `open` and tightens the check constraint. On prod it moves no rows.
- The step a month is on is worked out from its data by the workflow (below), not stored.
- Guards become one rule: a closed period can't be changed. That includes running reconciliation and posting closing entries, which today are also allowed on closed periods. Reopen stays as the way back. `/step-back` and `/status` are removed; `close` sets `closed`.
- iOS needs no change: it only checks `closed`.
- The "ready to close" push is sent by the workflow when reconciliation comes back clean, instead of on a status change. iOS doesn't read the push's `kind`, so the payload can change freely.

### `app/workflows/close.py`: one file
```
backend/app/workflows/
  __init__.py
  close.py
```
- **One file per workflow.** Everything specific to a workflow lives in its file; services hold only logic other code also uses. A future workflow gets its own `workflows/<name>.py`. This goes in `docs/backend.md`.
- `services/orchestrate.py` folds into `close.py` and is deleted: the digest and router prompt (used only by ingest) and the ingest loop. `schemas/orchestrate.py` becomes `schemas/close.py` (`CloseState` and the ingest event shapes).
- `get_state(db, period) -> CloseState`: the current step, and for each step `done` and `blocked_reason` (e.g. "3 documents need a source account", "1 document failed to parse").
- One function per step:

  | Step | Function | Done when | What it does |
  |---|---|---|---|
  | Ingest | `ingest` (streams progress) | No pending or failed documents | Route with the router agent, parse each document, classify once |
  | Review | none (edits through existing endpoints) | No staged transactions | The user fixes accounts, approves, rejects (duplicates included) |
  | Post | `post` | No approved, unposted transactions | Posts approved transactions to the journal. A row that can't post stays `approved`, and its reason (no source account, unbalanced paystub) becomes the step's `blocked_reason` |
  | Balances | `save_balances` | Every active, non-memo Asset and Liability account has a stated balance | Upserts stated balances. The form opens pre-filled (below). Memo accounts (e.g. unvested RSUs) are optional: they're a snapshot, not reconciled |
  | Reconcile | `reconcile` | A reconciliation run after the last change, with every row `reconciled` | Runs reconciliation, clears investment gaps with unrealized G/L entries, then, if gaps remain, runs the analyzer; sends the "ready to close" push when clean |
  | Close | `close` | Period is `closed` | Closing entries + equity rollup + `closed`, in one transaction. Refuses while any gap remains, and names the accounts |

- **Investment gaps are cleared automatically.** A gap on an investment or retirement account is market movement by definition, so `reconcile` posts one unrealized G/L entry per such account (the `post_unrealized_gl_targeted` logic) in the same transaction, instead of a click each (7 a month on prod). The entries show in the step, and deleting one (an ordinary adjusting entry) and reconciling again undoes it. `/reconcile/post-unrealized` and its buttons go.
- **Balances arrive pre-filled.** `get_state` returns a suggested balance per account, which the form shows marked by source, and you can overwrite any of them:
  - **from a statement** (mortgage principal, bank CSV balance; see Agents, tools and skills), or
  - **carried forward:** last month's stated balance for an account with no journal activity this month. On prod that's a quarter of all balances (43 of 172), every one of them with no activity.

  Nothing is saved until you confirm the step, so a suggestion never reconciles itself.
- **Reconciliation balances are computed once per step.** `reconcile` computes `compute_account_balances` once and passes it to the gap list, the analyzer and the response.
- The workflow owns sequencing, guards and commits. Ingest commits per document, so one bad file doesn't roll back the others; every other step is one transaction.
- Review isn't a function because it's many small edits. The workflow only reports when it's done.

### `services/` changes
- **Services flush, callers commit.** The `db.commit()` calls in services go; routes and the workflow commit. This is what makes a step atomic. Two cases to handle:
  - **A failed parse.** `parse_document` commits `failed` itself today. Instead it raises, and `close.ingest` rolls back, marks the document `failed` and commits.
  - **Background tasks.** `apns.notify_user_background` opens its own session, so it keeps its commit. It's the only one.
- **Read and decode each file once.** Ingest downloads each pending document once and decodes it once (PDF to text, CSV/XLSX to rows), holding the decoded content until that document is parsed. The router's preview is a slice of it; `parse.parse_document` takes the decoded content instead of fetching the file. Reparsing one document is a single download. Memory is a month's worth of decoded text, bounded by `max_upload_size_mb`.
- **Load the chart of accounts once per run.** Ingest loads it once and passes it on: keep terms for every scrub, choices for the router, paystub mappings (compiled once, not queried per line), the classifier's table. `parse.account_keep_terms` goes.
- **One parse-then-classify.** `close.ingest` is the only place it happens. `ingest(document_id=…)` reparses one document with its current type and source account (which you may have corrected), skipping the router. `document.parse_and_classify` goes.
- **A reparse never double-counts.** `ingest(document_id=…)` refuses a document with posted rows ("unpost it first"), and reparsing opening balances deletes the document's earlier opening entry in the same transaction.
- **Period counts in one query.** `get_state` and the period summary count `raw_transactions` with one `GROUP BY status`, not five queries.
- **Guards in one place.** An `OpenPeriod` dependency next to `ExistingPeriod` (`dependencies/period.py`) returns 400 for a closed period on edit routes; the workflow checks the same. The `*_checked` wrappers and per-service status checks go.
- **Dead code removed:** `review_queue` (model, table, deletes, the two test fixtures), reconciliation status `adjusted` (constraint and `StatusBadge`), `/periods/{id}/parse`, `parse_period`, `parse_all_documents`, `parseAllDocuments`, `/orchestrate-parse` (non-streaming) and its wrapper, `/step-back`, `/status`, `reconciliation.create_unrealized_gl_entry` and its tests.

### Agents, tools and skills

Tools and skills go where they remove work from the user, not on every agent. The rule in `docs/agents.md` still holds: an agent gets tools only when what it needs depends on what it finds. The extractors (statement, paystub, mortgage), the schema mapper and the router keep their shape: their input is one document or a fixed digest.

What makes the close slow today, and the change for each:

- **The classifier has no memory.** Every month the same merchants go to the model fresh, and your corrections are lost. Your corrections are kept: `transaction.update_account` writes `suggested_account_code` at confidence 1, and posted rows keep it.
  - **In code, first:** a staged row whose normalized description (`parse._normalize_description`) was posted in earlier periods, **always to the same account**, gets that account at confidence 0.95: above the flag threshold, below the 1.000 that your own edits write. `classify_period` already skips rows with confidence above 0, so they never reach the model. This replaces the `suggest_for_statement_txn` stub. On prod that rule is right 95% of the time (320 of 338). A description posted to different accounts (161 rows, the most recent one right only 44% of the time) isn't matched in code and goes to the classifier, which sees the split through `past_classifications`.
  - **`tools/history.py`:** a `history` toolset with `past_classifications(merchant)`, which returns how similar descriptions were posted in earlier periods (scrubbed in the service it calls, limited, newest first). The classifier uses it for rows code couldn't match, such as descriptions with a changing reference number.
  - **`skills/classify-transaction/`:** the steps the classifier follows: check history, then transfers between your own accounts (card payments, savings moves), refunds, then categories. The sign rules move out of `INSTRUCTIONS` into the skill.
  - The classifier gains `deps_type=PeriodDeps`, the `history` toolset and the skill, like the reconciliation agent.
- **You type every stated balance by hand,** about 16 a month. Statements print some of them:
  - **Mortgage statements** (PDF) print the outstanding principal. `ExtractedMortgage` gains `principal_balance` (optional), and ingest stores it on the document.
  - **Bank CSV exports** have a running-balance column (`Balance` in both Bank OZK layouts). `statement_mapper` learns a balance alias, and ingest suggests the balance of the latest posted row by date, on or before period end. It uses the row's date, not its place in the file, because exports may list newest first.
  - A new nullable `documents.statement_balance` holds what a statement printed; `get_state` suggests it for the document's source account (for the mortgage, the loan account). Credit cards and anything else are typed, unless carried forward (see the workflow). With statements and carry-forward together, about 6 of the 17–19 monthly balances arrive filled in.
  - The PDF statement extractor isn't changed: nothing on prod uses it.
- **Reconciliation analysis is a separate click, and can't spot a missing statement.**
  - **`tools/ledger.py`** gains `account_documents(account_code)`: the documents uploaded for the account this period, with type and parse status.
  - **`skills/reconcile-gap/`** gains a first cause to check: a missing or unparsed statement (a gap equal to a whole statement's activity).
  - `close.reconcile` runs the analysis itself when gaps remain, so the step shows causes without another click. `/reconcile/analyze` stays for running it again.

Where agent runs live: services run agents other code also uses (classifier, extractors, reconciliation analysis). The router runs only in ingest, so its prompt building and run move into `workflows/close.py` with the rest of the orchestrate code. `docs/agents.md` is updated to say so.

### Efficiency: one pass through each document

The lifecycle after the changes above, per ingest run:

1. Load the chart of accounts and private terms once.
2. Per pending document: one download, one decode.
3. One router call over the previews.
4. Per document: extract (model only for PDFs and unrecognized CSV headers), save rows. Model calls run concurrently; database writes stay sequential on the one session.
5. History match in code, then one classifier pass, batches concurrent.

What goes:
- The second download and decode of every file.
- Repeated account queries (per PDF, per paystub line, per service).
- Five separate scrub wrappers: one `scrub.for_llm(text, kind, keep_terms, redact_terms)` is the only way text reaches a model, with `kind` choosing the options each boundary needs today (`document`, `table_sample`, `description`). The coverage check runs this same function, so what it checks is what ships.
- The `SCRUB_BEFORE_LLM` switch, which can send everything out raw. Nothing needs it off.

Concurrency is limited to the model calls, which hold no session: gather the extractions (and classifier batches), then write results in order. A semaphore caps calls at a few at a time so the gateway isn't flooded. Measured in Logfire before and after: ingest wall time for a month, model call count, storage reads.

### Routes
`routes/close.py` under `/periods/{period_id}/close`:
- `GET ""` → `CloseState`
- `POST /ingest` → SSE stream (body may name one `document_id` to reparse it)
- `POST /post`, `POST /balances`, `POST /reconcile`, `POST /finish` → the new `CloseState`

Review edits (account, approve, reject, manual entries), reopen, unpost and the reconciliation analyzer keep their current endpoints. `/periods/{id}/balances`, `/periods/{id}/post`, `/periods/{id}/reconcile` (POST), `/reconcile/post-unrealized`, `/reconcile/post-closing` and `/reconcile/post-equity-rollup` are replaced by the close routes and removed in step 6.

### Frontend
- The wizard is the only way to close a month. It loads `GET /close`, opens on the step it names, disables blocked steps and shows the reason.
- The Journal and Reconcile pages become panels inside the wizard's Review and Reconcile steps (their tables are moved, not rewritten). Their routes redirect to the wizard.
- The Period detail page becomes a summary (documents, counts, status) with a "Continue close" button. Upload stays there and in the wizard's Ingest step.
- `PeriodStepper`, `WorkflowHint` and the client-side status logic are removed. The Periods list shows `open` or `closed`.

### Not changing
- The report services (`dashboard.py`, `statements.py`) load journal lines into Python. It's fine at one user's scale and easier to read than SQL.
- The extractors' prompts, the router agent, the scrubber and transaction statuses (staged / approved / rejected / posted).
- `AGENT_MODEL` (Haiku for every agent). Revisit only if 5b doesn't cut review.
- Database work stays sequential on one session per request. Only model calls run concurrently (see Efficiency).

### Optional, after step 7
Worth doing only if the close still feels slow once the steps are done:
- **Route by filename before the router.** A pending document whose filename, with digits and month names removed, matches earlier documents that all had the same type and source account gets that type and account without the router. The router runs only for the rest, and not at all when nothing is left. On prod every pattern has meant one type and account so far. It saves one model call a month.
- **One closing entry.** Closing entries go to 300103 and the rollup moves the total to 300102. Inside `close`'s one transaction, a single entry could close income and expense straight to 300102. In the backend only `reconciliation.py` uses 300103, so `post_equity_rollup`, its preview and the two "already posted" checks would go. The catch: from that month on the ledger looks different from the months already closed.

## Steps

Each step is one PR (0 and 4 are two, 5 is three), merged and checked on staging before the next. Each leaves the app working, so the frontend changes needed to keep it working ship with the backend change that needs them.

0. **Scrubbing.** Two PRs, detection first:
   - a. **Detection.** `scrub.for_llm` replacing the five wrappers, and `SCRUB_BEFORE_LLM` removed; `scripts/check_scrub.py` (calling `scrub.for_llm`); the labelled-name and name-above-address rules, and any rule the coverage check calls for. Tests: each rule has cases it must catch and look-alikes it must leave (merchants, account names, payroll labels, amounts). Ships when the coverage check is clean. It closes most of the prod gap without any configuration.
   - b. **Private terms.** Migration, `services/pii_term.py`, `routes/pii_terms.py`, the scrubber taking `redact_terms`, learning from `ScrubReport.detected`, the Accounts page list, removing the env var. Tests: name and number terms are redacted at every LLM boundary (extractors, router digest, classifier, reconciliation tools), numbers keeping their last 4; a card number is refused; a detected value is saved once, never when it's an account name, and never appears in a log line. Then parse one document on staging and prod and check `identity=N` in the logs.
1. **Dead code.** Migration dropping `review_queue` and `adjusted`. Remove `/periods/{id}/parse` and its services, the non-streaming orchestrate route and wrapper. Frontend: drop `parseAllDocuments` and the `adjusted` badge; the Period detail page's Parse all uses the stream.
2. **Two statuses.** Migration mapping `pending_review` and `pending_close` to `open`. `OpenPeriod` guards; `*_checked` wrappers, `/status` and `/step-back` go. Until step 4, `POST /periods/{id}/close` sets `closed` (the client still posts closing entries and the rollup first) and a clean `POST /reconcile` sends the "ready to close" push. Frontend: the wizard stops setting the status before posting and closes through the status-free path; drop the status buttons, `PeriodStepper` and `WorkflowHint`; the Periods list shows open or closed.
3. **Services flush, callers commit.** Mechanical, one service at a time, tests green after each. Parse failures are marked by the caller. Until step 4, `orchestrate.py` is the caller for ingest: it commits per document, each parse in a savepoint so a failure undoes only that document. Deletes return storage keys and the route removes the files after committing.
4. **The workflow.** Two PRs, so ingest's speed can be measured against a run of the moved code:
   - a. **The workflow (#69).** `workflows/close.py` (absorbing `services/orchestrate.py` unchanged; `tests/test_orchestrate.py` becomes `tests/test_close.py`), `schemas/close.py`, `routes/close.py`. `document.parse_and_classify` goes; `/documents/{id}/parse` calls `ingest(document_id=…)`, which refuses a posted document. Post reports the rows it couldn't post; balances arrive carried forward; reconcile clears investment gaps itself and computes balances once; period counts in one query. Frontend: the unrealized G/L buttons go, and the balance form shows suggestions. Tests per step: it finishes and `get_state` moves on; a blocked step changes nothing; a failure partway rolls back. It replaces three stopgaps from steps 2–3: `POST /periods/{id}/close` (becomes `/close/finish`, which also posts the closing entries and rollup in the same transaction), the "ready to close" push in the `POST /reconcile` route (moves into `close.reconcile`), and orchestrate's own per-document commits and savepoints (move into `close.ingest`). Done in #69, with these choices:
     - **Carry-forward leaves out memo and investment accounts.** On prod, last month's balance was right 39 of 39 times for non-memo accounts with no activity, and 0 of 10 for memo (RSU) accounts. Investment accounts only look inactive until reconcile posts their unrealized G/L.
     - **Reconcile is done when the last run still matches the live balances.** Any change since, deletions included, means reconcile again, with no timestamps to keep.
     - **`blocked_reason` is what the user must do or fix.** It's None when the step's own button finishes it (pending documents, an unrun reconciliation).
     - **`finish` skips closing entries or a rollup already posted by hand**, for the Reconcile page's buttons until step 6 (which removed them).
     - **`/documents/{id}/parse` goes through `close.reparse`.** Reparsing opening balances replaces the earlier entry (in `parse.parse_document`).
   - b. **Ingest efficiency.** Read and decode each file once; load the chart of accounts once and compile paystub mappings once; model calls concurrent behind a semaphore, writes sequential. Done in #70, with these choices:
     - **A parse is three parts.** `parse.prepare` (session: type check, redaction, term learning), `parse.extract` (no session: the model calls or the mapper) and `parse.save` (session: replace the rows). `parse_document` runs the three in a row for one document; `close.ingest` prepares every document in order, extracts them concurrently, then saves them in plan order.
     - **Preparing stays sequential**, so a term learned from one document is redacted from the next before any model sees either. `term.learn` returns what it kept, and the run adds it to the terms it holds.
     - **`file_readers.decode`** decodes by extension once; the router's peek and the parse share the result. A file that can't be read fails its parse with the reader's message, without a second download.
     - **`parse.ParseContext`**: keep terms, private terms and compiled paystub rules from one accounts query and one terms query per run. `suggest_for_paystub_line`, `account_keep_terms` and the `suggest_for_statement_txn` stub go (5a adds the history match in its place). The classifier keeps its own accounts query, one per run.
     - **`MODEL_CONCURRENCY = 4`** (`agents/models.py`) caps the extractions, and separately the classifier's batches. Storage reads run concurrently too.
     - **Checked on staging, 2026-12-20.** November's ingest (4 files) made one storage read per document (the Render logs show 4 GETs), and the paystub and mortgage extractions started in the same millisecond. One decode per file and a fixed number of account queries are held by `test_ingest_reads_and_decodes_each_file_once` and `test_account_queries_do_not_grow_with_paystub_lines`; the traces don't record queries. Against the last pre-4b ingest of the same month on staging (`orchestrate-parse`, 17:27), wall time fell from 52.5 s to 45.8 s while also running the classifier (12.6 s) inside it. About 14 s of each run is spent between downloading the files and building the router's digests, mostly reading the PDFs, on staging's free instance.
5. **Agents, tools and skills.** Each measured on staging before the next:
   - a. History match in code, only for descriptions always posted to one account, at confidence 0.95, replacing the stub (no agent change). Done in #71, with these choices:
     - **It runs at the start of `classify.classify_period`**, so ingest and the Journal page's Classify button both use it. Rows it matches count in the returned total and never reach the model.
     - **One query per run:** posted rows in other periods, grouped by normalized description (the SQL twin of `parse.normalize_description`), kept when they name exactly one account and that account is active.
     - **Measured on staging, 2026-12-20 (November).** 36 of the 74 bank and card rows were matched from history (2 at ingest, 34 when the card statement was parsed again); 2 of the 36 were changed by hand (5.6%), just over the 1-in-20 target. Counted from the logs, and by rebuilding the match in SQL against the posted rows, since `ai_model` wasn't deployed yet.
   - b. Classifier with the `history` toolset and the `classify-transaction` skill. Done in #72, with these choices:
     - **`ClassifierDeps(history)`, not `PeriodDeps`.** Since 4b the classifier's batches run concurrently, and they can't share the request's session. `services/history.py` loads posted rows from other periods once per run (one query, grouped by normalized description and account, descriptions scrubbed), and `past_classifications` searches it in memory: substring match on the normalized description, active accounts only, newest first, at most 10.
     - **5a's match reads the same history** (`History.single_account`), so a classify run makes one history query, not two.
     - **The skill asks for every lookup in one response**, so history costs one extra model round trip per batch, plus one to load the skill.
     - **Measured on staging, 2026-12-20 (November).** 18 of the 38 rows the model classified were changed by hand. Across the month 20 of 74 rows (27%) were changed, against 26 of 73 (36%) for the same month on prod with the old classifier, and 26–44% for August to October. Ongoing accuracy is read from `ai_account_code` from now on (agent evals).
   - c. `documents.statement_balance` (migration); mortgage principal and bank CSV balances suggested in the Balances step; `account_documents` and the reconcile-gap update; `close.reconcile` runs the analysis. Done in #73, with these choices:
     - **The mapper reads a running balance** (`BALANCE_ALIASES`) into `MappedTxn.balance`, alias-resolved layouts only; the schema mapper isn't asked for one. `statement_mapper.closing_balance` takes the latest row dated on or before period end; on a tie it takes the last row of that date in date order, reading the file's direction from its first and last dates.
     - **Only `bank_statement` exports keep a balance.** A card export's balance column may not follow the ledger's sign, so it's left out.
     - **A mortgage statement's balance is the loan's** (`parse.MORTGAGE_LOAN_ACCOUNT`, 210102), not the checking account that paid it. Liabilities are stated positive, as printed.
     - **A statement's balance beats carrying forward**, and is suggested for any reconciled account, investments included. When two statements cover one account, the one parsed last wins.
     - **`account_documents`** returns each document's type, parse status, row count, net amount and printed balance; a mortgage statement counts for the loan too. File names are scrubbed.
     - **The analysis isn't stored.** `POST /close/reconcile` returns it on `CloseState.analysis` when gaps remain; a failed analysis leaves the reconciliation saved and returns none. The wizard shows it in the Reconcile step; `/reconcile/analyze` runs it again.
     - **Measured on staging, 2026-12-20 (November).** One balance came from a statement: the mortgage's, which matched the saved balance. The bank export has a `Balance` column, but the bank leaves it empty in every month from July to November, so no bank balance can be read from it. The ~6 target assumed it was filled; the code is right, the data isn't there. The rest arrive carried forward (4a).

   Tests follow `docs/agents.md`: `FunctionModel` scripts the tool calls and checks the skill body and tool results reached the model; history matching and balance suggestions are tested in service tests.
6. **One close interface.** The wizard on `/close`; Journal and Reconcile become wizard panels; the Period detail page becomes a summary. Remove the endpoints the close routes replaced. Vitest for the wizard's step logic. Done in #74, with these choices:
   - **Six wizard steps, one per backend step** (`utils/closeSteps.ts`), in `CloseState.steps` order. A step can be opened when it's done or the month has reached it; later steps are disabled. The open step's `blocked_reason` shows above it.
   - **After a step's call the wizard goes where the new `CloseState` says.** Post, Save balances, Reconcile and Close month each make one call and open `current_step`; Documents and Review have a Continue button, enabled once the backend says the step is done.
   - **Panels live in `components/close/`:** `DocumentsPanel` (upload, parse, source account, reparse, unpost, delete, manual transactions; also on the Period page), `ReviewPanel` (the Journal page's To review and Approved tabs), `JournalEntriesPanel` (the Post step: entries and the manual entry form), `ReconcilePanel` (the Reconcile page without its closing and close cards; an Adjusting entry button opens the manual entry form). Every edit refetches the period's queries (`useRefreshPeriod`), so the close state follows.
   - **Saving balances sends only filled-in values.** Before, an empty field was saved as 0, which could mark the step done with a wrong balance.
   - **`/periods/{id}/journal` and `/reconcile` redirect to the wizard.** The Period page is a summary: counts, documents, Reopen and the danger zone.
   - **Removed endpoints:** `POST /periods/{id}/balances`, `/post`, `/reconcile`, `/reconcile/post-unrealized`, `/post-closing`, `/post-equity-rollup` (and `post_unrealized_gl_targeted`). `GET /reconcile` and `/reconcile/analyze` stay. iOS used none of them.
   - **Checked in the browser:** November was closed on staging through the wizard (step 7).
7. **Docs and release.** Update `docs/architecture.md`, `docs/backend.md` (the routes → workflows → services layering and the one-file-per-workflow rule), `docs/agents.md` (where agent runs live, the new tools and skill) and the README agent table and walk-through. Close one month end to end on staging, then deploy prod by hand.
   - **Docs done** (#75): architecture, backend and agents were updated in the PR for each step; this PR rewrites the README's close walk-through for the six wizard steps and the ingest stream.
   - **Staging close, 2026-12-20.** November 2026 was deleted on staging, created again, and closed from its four original files through the wizard. Against prod's November: all 19 stated balances, every balance sheet account's change and net income (a loss of $3,178.66) match to the cent. 8 rows landed in a different expense category, netting to zero (5 small Walmart charges Groceries vs Dining, where prod itself was inconsistent; 2 Topgolf Entertainment vs Hobbies; 1 bar Dining vs Alcohol). The card payment now posts from the card statement instead of a manual entry. 20 of 74 bank and card rows were changed by hand; history matches can't be told apart from the model's 0.95 until agent evals step 0 ships. Only the mortgage statement supplied a balance.
   - **Prod, 2026-12-20.** Backend and frontend deployed by hand at `493a577`; pre-deploy applied `bac4841f9b88`; `/api/health` 200; the wizard loads a closed month.
   - **Found on the way, fixed after:** an empty month opened on Balances with Documents, Review and Post done; the closing preview hid negative amounts and showed a zero rollup before closing; unknown URLs rendered a blank page; the step's action button sat under long lists; and a posted entry's account couldn't be changed from the Post step. Fixed in #78 and in the PR after it, which adds `POST /close/recategorize`: `close.recategorize` unposts the row's entry, sets the account and posts that entry's rows again, all or nothing.
   - **Market adjustments need approval (#80).** In November, reconcile posted HSA – Investments' gap as market movement while HSA CONTR still sat on HSA – Cash: a $486.71 loss, then a second $147.00 after the fix. Reconcile now only proposes investment gaps (`CloseState.market_review`: the month's whole movement and what's already posted). `POST /close/market-adjustments` posts the approved ones, replacing the month's earlier market entries on those accounts with one entry each. While another account has a gap, the wizard warns and selects nothing. The analyzer runs only for non-investment gaps.

## How we'll know it works

- **Smoother:** a month closes on staging with one call per step and no `/status` calls in the network tab. Reloading on any step lands on that step.
- **Atomic:** forcing an error between closing entries and the rollup leaves the period `open` with no closing entries.
- **Simpler:** `services/` has one `db.commit()` (the APNs background task), no status checks other than "closed" and one parse path. Backend and frontend line counts both go down.
- **Faster:** in Logfire, ingest makes one storage read and one decode per document, a fixed number of account queries per run (not per line), and its wall time for a month drops against a run recorded before step 4.
- **Less work:** on a staging month copied from prod, before and after step 5, count the transactions you change by hand after ingest and the balances you type. Most repeat merchants should arrive classified, with fewer than 1 in 20 history matches changed by hand; about 6 of the 17–19 balances should arrive filled in; reconcile needs no unrealized G/L clicks.
- **Correct:** reparsing a posted document is refused; a row that can't post shows its reason in the Post step.
- Tests green at every step: pytest, ruff, alembic check, vitest, oxlint, tsc.

## Left to do

- [x] 0a. Detection rules, coverage check clean on real documents (#61, prod 2026-12-20)
- [x] 0b. Private terms table and learning, on staging and prod (#62, #64; prod 2026-12-20)
- [x] 1. Dead code (#63, staging and prod 2026-12-20)
- [x] 2. Two statuses (#66, staging and prod 2026-12-20)
- [x] 3. Services flush, callers commit (#67, 2026-12-20)
- [x] 4a. The workflow (#68, #69, staging 2026-12-20)
- [x] 4b. Ingest efficiency (#70, staging 2026-12-20; checked: one read per document, 52.5 s → 45.8 s)
- [x] 5a. History match in code (#71, staging 2026-12-20; 36 of 74 rows matched, 2 changed by hand)
- [x] 5b. Classifier with history tools and skill (#72, staging 2026-12-20; 27% of rows changed by hand, down from 36%)
- [x] 5c. Statement balances, `account_documents`, automatic analysis (#73, staging 2026-12-20; 1 balance from statements: the bank export's balance column is empty)
- [x] 6. One close interface (#74, staging 2026-12-20; closed November in the browser)
- [x] 7. Docs (#75), a month closed on staging, prod (2026-12-20)
