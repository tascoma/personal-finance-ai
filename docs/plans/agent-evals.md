# Agent evals

**Status:** in progress. Step 0 (keep the AI's suggestion) is on prod since 2026-12-20; step 1 (harness, Haiku baseline) is done; step 2 (model sweep) is in `main` and checked on staging, the classifier runs on GPT-6.1 Terra; step 3 (router and extractor evals, month replay) is built. Steps 0–2 and the router eval are on prod since 2026-12-21. Step 4 is next. Close step 0a, its prerequisite, is done. The [assistant](assistant.md) reuses the harness and the per-agent model map for its own eval. Checked against the local copy of prod on 2026-12-20.

## Goal

Three outcomes:

1. **The cheapest model that meets the best standard, per agent.** Past months are replayed through the models the gateway offers. Each agent gets the cheapest one that does as well as the best one found. Today every agent runs Haiku (`AGENT_MODEL` in `app/agents/models.py`).
2. **Agents that get better from their mistakes.** A replay finds where the agents go wrong and proposes a fix. The fix can change, add or delete an agent, skill or tool, and it has to prove it helps before you accept it.
3. **A live accuracy number.** From now on the app records what the AI suggested alongside what you posted, so accuracy can be read straight from the data.

## Where we are

**Your reviewed data is the answer key.** Every posted row went through your review, so its journal line holds the right account. On the local copy of prod:

| Agent | Answer key | Inputs available | Usable now? |
|---|---|---|---|
| Classifier | 753 bank and card rows, posted to their final account | Description, amount, date (in the DB) | Yes |
| Router | Document type and source account of 43 documents | Filename in the DB; the preview needs the file | Partly (filename only) |
| Paystub extractor | 347 posted rows from 12 paystubs | The PDFs | Needs the originals |
| Mortgage extractor | 21 posted rows from 8 statements | The PDFs | Needs the originals |
| Schema mapper | Column mapping implied by the posted rows | CSV/XLSX headers and sample rows | Needs the originals |
| Reconciliation analyzer | 75 adjusting entries you made by hand (the gap's cause and account) | Balances, ledger | Weak, later |
| Statement extractor (PDF) | None: unused on prod | n/a | No |

**What the AI suggested has been lost.** Correcting a row overwrites `suggested_account_code` (`transaction.py:182`) and sets the confidence to 1. That applies to 572 of the 1,121 posted rows, which most likely means you corrected them. So the database says what was right but not what the AI said, and today's accuracy can't be read from it. A replay works around this. Keeping the suggestion fixes it going forward. (`review_queue` was meant for this, with `llm_suggestion` and `user_decision`, but it was never written.)

**Most original files aren't in storage.** 14 of 42 are in staging storage and the rest are in OneDrive. The coverage check in the close plan (step 0a) needs the same local folder of originals.

## Decisions

### Replay, don't simulate
An eval case is a real past input and its reviewed answer. No synthetic data is generated: the history is already labelled, and synthetic merchants wouldn't teach anything about yours.

### `pydantic_evals`, in `backend/evals/`
It's already installed (it comes with `pydantic-ai`) and fits the stack: `Dataset`, `Case`, evaluators, a report table, and Logfire traces.
```
backend/evals/
  build.py          # local DB (+ originals folder) -> cases
  run.py            # python -m evals.run classifier --models haiku,sonnet
  classifier.py     # one file per agent: task + evaluators
  router.py
  extractors.py
```
- **Cases are never committed.** `build.py` writes them to a gitignored folder. They hold your transactions.
- **Every case goes through `scrub.for_llm`**, exactly as in production, so the eval measures what ships and sends nothing raw. This makes close step 0a a prerequisite.
- **Runs are local and by hand**, against the local copy of prod, through the gateway. Not in CI: they cost money and need your data.

### No peeking at the future
A replayed month sees only what existed before it. The classifier's history (close step 5a/5b) is cut off at that period's start, and its chart of accounts is the current one. Otherwise history matching would score itself on its own answers.

### What each eval scores
- **Classifier:** exact account match. Also reported: accuracy on rows it was confident about (confidence at or above the flag threshold), how many it flagged, and its accuracy per merchant group (to find splits like Walmart grocery vs household).
- **Router:** document type and source account both right.
- **Extractors:** after the rows are matched by date and amount, rows found, rows missed, rows invented and wrong amounts. A paystub must still balance.
- **Every eval:** cost and wall time per case, from the gateway's usage.

### Picking a model: cheapest that meets the best
- **Candidates: the gateway's catalog.** `evals/models.py` lists every gateway model worth trying (`gateway/<provider>:<model>`) with its price per million input and output tokens. You refresh it by hand from the gateway's model list. A model that can't do structured output or tool calls scores zero on its own and drops out.
- **Providers you're willing to send data to.** Each provider in the list is one more company that sees your scrubbed statements. The list names only providers you've approved, and adding one is a deliberate edit.
- **The standard is the best score found.** For each agent, the bar is the highest score any candidate reaches. A model meets the bar if its score is within the run's noise of the best, measured by running the top models more than once. The agent gets the cheapest model that meets the bar, priced by the cost of replaying a month. There's no fixed number to pick. If a cheaper model reaches the best score, it wins.
- **What "score" means per agent.** The classifier is scored on accuracy. The extractors and schema mapper must miss and invent no rows first, and only then is accuracy compared, because a dropped row costs more review than a wrong account. A model that ever breaks a paystub's balance doesn't meet the bar.
- **Screen, then confirm, to keep the sweep cheap.** Every candidate runs on a small screening set (about 2 months). The ones near the top run on all months, several times. Most of the catalog costs only the screen.
- **Per-agent models.** `AGENT_MODEL` becomes a map in `app/agents/models.py` (`MODELS = {"classifier": ..., "router": ...}`). Each entry gets a comment with the date and report it came from. The close plan's "not changing `AGENT_MODEL`" line is lifted by this plan.
- **Re-run when things change.** That means when the gateway adds models or changes prices, and after any self-healing change, because a better prompt can let a cheaper model meet the bar.

### Self-healing, with you approving
"Self-healing" means the evals find a weakness, a fix is built and proven, and you merge it. Nothing changes in the app by itself.

**What a fix can be.** Anything under `app/agents/`, `app/skills/` and `app/tools/`, plus the service code that calls them:

| Change | Example from this app |
|---|---|
| Edit an agent's instructions or output type | Move the sign rules out of the classifier's `INSTRUCTIONS` |
| Edit a skill | Add a rule for Walmart and Sam's Club splits to `classify-transaction` |
| Edit a tool | Have `past_classifications` return amounts too |
| Add a skill or tool | `account_documents`, so the analyzer can spot a missing statement |
| Add an agent | A separate agent for rows the classifier keeps flagging |
| Delete a tool | Delete a tool the traces show is never called, or whose removal doesn't lower the score |
| Delete an agent | Replace it with code that scores as well, e.g. history matching for repeat merchants, or routing by filename |
| Merge or split agents | Split the classifier by bank or card, or merge two extractors with the same shape |

**Who does it: Claude Code, through a project skill.** Changing several agents, skills and tools means writing code, not tweaking a prompt, so building a "fixer" agent inside the app would be the wrong tool. `.claude/skills/improve-agents/SKILL.md` is the procedure:
1. **Run the evals** and read the report: misses grouped by pattern (same merchant, document type, wrong account), and from Logfire, which tools each agent called and how often.
2. **Pick one weakness** and propose the smallest change in the table that should fix it.
3. **Build it in a worktree** with tests, following `docs/agents.md`.
4. **Prove it** (below). A change that fails is dropped, and the attempt goes in the report so it isn't tried again.
5. **Open a PR** with the before/after table, the cost change, and what was added or deleted. You merge it or not.

**Proving it.**
- **Held-out months.** Fixes are worked out on older months and judged on the latest 3, which the fix never sees while it's being built. This keeps fixes from memorising your history.
- **No regressions.** A change can't get cases wrong that the old version got right, unless it gains clearly more than it loses, and the PR lists them.
- **The whole month, for structural changes.** Adding, deleting, merging or splitting an agent changes what flows between steps. Those changes must also pass a **month replay**: ingest, routing, extraction and classification of a held-out month end to end, scored on the final posted rows. Edits inside one agent need only that agent's eval.
- **Deleting needs the replay too.** Removing an agent or tool must leave the month replay's score unchanged or better, at lower cost or with less code.
- **Re-pick the model.** After a change lands, the model sweep runs again for the agents it touched.

### Keep the suggestion from now on
`raw_transactions` gains `ai_account_code`, `ai_confidence` and `ai_model`, written once when the classifier (or history match) suggests an account and never overwritten. Your edits keep writing `suggested_account_code`. From then on, the share of rows where `ai_account_code` = the posted account is the classifier's live accuracy, per model, with no replay needed. This is the one change that touches the app, and it's small enough to ship first.

## Steps

Each step is one PR.

0. **Keep the AI's suggestion.** Migration adding the three columns, written in `classify.py`. Tests: a suggestion is recorded once; editing the account leaves it. Done in migration `fa29f98b9ed4`, with these choices:
   - **A history match counts as the AI's suggestion**, with `ai_model = 'history'`, so its accuracy can be read apart from the model's.
   - **Only the classifier's rows.** Paystub rows (mapped in code) and rows you add by hand keep the three columns empty. A code the model invents outside the chart isn't recorded; the row is flagged as before.
   - **Rows already in the database stay empty.** Their suggestion was overwritten when you edited them, so there's nothing to backfill.
   - **The accuracy query:** `select ai_model, avg((ai_account_code = suggested_account_code)::int) from raw_transactions where status = 'posted' and ai_account_code is not null group by ai_model`.
1. **Harness and classifier eval.** `evals/build.py` (classifier cases from the local DB, month by month), `evals/classifier.py`, `evals/run.py`. A baseline report for Haiku. Needs close step 0a (scrubbing).
   Done on branch `feat/evals-classifier`, with these choices:
   - **Cases are built in memory on every run, not written to a folder.** Building all 11 months takes about a second, and nothing with your transactions lands on disk. Only the misses file does (scrubbed descriptions), in the gitignored `backend/evals/out/`.
   - **History is cut off with `history.load(..., before=period_start)`.** That's the one app change, and production doesn't pass it. `classify.classifier_prompt` is now public so the eval sends exactly production's prompt.
   - **Only bank and card rows** (753). Paystub and mortgage rows are mapped in code.
   - **Rows history matches in code are scored apart** (`hist`) and never reach the model, as in production. `model` accuracy is what a model sweep compares.
   - **Baseline, Haiku, 2026-12-21** (`python -m evals.run classifier`, 11 months):

     | Rows | All | Model rows | History rows | Confident | Flagged | Cost |
     |---|---|---|---|---|---|---|
     | 753 | 76.5% | 61.7% (of 415) | 94.7% (of 338) | 80.4% | 50.8% | $0.08 |

     Most model misses are between the spending accounts: Fuel posted as Groceries (28), Dining Out as Groceries (16), Household Supplies as Groceries (13), Groceries as Dining Out (10), Personal Care as Groceries (8). That's the Walmart and Sam's Club pattern, and a target for step 4.
2. **Model sweep for the classifier.** `evals/models.py` with the approved providers' catalog and prices. Screen, then confirm, then pick the cheapest model that meets the best score. Add the per-agent model map. Check that staging's classify results match the eval.
   Built 2026-12-21 on branch `feat/evals-sweep`, with these choices:
   - **Candidates: Anthropic, OpenAI and Google only** (the approved providers; `evals/models.py` refuses any other). The top tiers are left out on cost: Opus, Fable, Sonnet, GPT-6.2 Sol, GPT-6.3 Astra, Gemini 4 Hydrogen, Neon, Argon, Carbon and Gemini 3.8 Flash. Prices come from the catalog, so a run's cost doesn't depend on the gateway's price data.
   - **`--screen`** runs the 2 latest months; **`--repeat n`** scores each pass apart, prints the spread (`± run`), and picks the cheapest model whose model-row accuracy is within the larger spread of the best's, with no failed batches.
   - **Per-agent model constants, as in webapp**: `CLASSIFIER_MODEL`, `ROUTER_MODEL`, `STATEMENT_MODEL`, `PAYSTUB_MODEL`, `MORTGAGE_MODEL`, `SCHEMA_MAPPER_MODEL`, `RECONCILIATION_MODEL` in `app/agents/models.py`. All but the classifier stay on Haiku until step 3 measures them.
   - **A description history posted to several accounts is always flagged** (`History.is_split`), with the model's pick pre-filled. "Several" means no one account holds 90% of its past postings (`SPLIT_SHARE`): the first staging run flagged every model row, because one stray posting (a single Chick-fil-A row on Groceries, against 39 on Dining Out) made a merchant count as split. Walmart and Sam's Club rows, where one store sells fuel, groceries, games and household goods, were 60% of every model's misses: no model can tell them apart from the text. The eval counts them as never confident, as production does.
   - **The Walmart HQ campus cafeteria is Dining Out** from now on. The 35 older rows posted to Groceries stay as they are (small amounts).
   - **Screen** (9 models, 2 months, about $2): GPT-6.1 Terra, GPT-6 Luna, Sonnet, Gemini 3.5 Flash-Lite, Gemini 3.8 Flash and Gemini 4 Hydrogen tied at 54.9% on model rows; Haiku and GPT-5.4 Mini 50.7%; Gemini 3.1 Flash-Lite 32.4% (no answer for 32 rows).
   - **Confirm**, 11 months × 3, with the flag rule:

     | Model | All | Model rows | ± run | Right when confident | Flagged | $/month |
     |---|---|---|---|---|---|---|
     | **GPT-6.1 Terra** | 79.1% | 66.4% | 0.1% | 89.8% | 56.9% | $0.047 |
     | GPT-6 Luna | 78.1% | 64.6% | 0.7% | 81.7% | 52.1% | $0.005 |
     | Claude Haiku 5.5 | 76.8% | 62.2% | 1.4% | 83.5% | 61.1% | $0.007 |

     Without the rule, GPT-5.4 Mini scored 56.5% and Gemini 3.5 Flash-Lite broke (43 failed batches). **The classifier moves to GPT-6.1 Terra**: the only model that meets the bar, and about half as many wrong rows that skip review as Haiku (≈ 1.7 a month vs 2.4). It costs about 4 cents a month more than Luna.
3. **Router and extractor evals, and the month replay.** Cases from the originals folder (the same one the scrub coverage check uses). Sweep models for each. Add the end-to-end month replay that structural changes are judged by.
   Router eval built 2026-12-21 (branch `feat/evals-router`):
   - **`python -m evals.run router --originals <folder>`** (or `EVALS_ORIGINALS`): one case per closed month, its documents in one router call, each read from `<folder>/<MM>_<Month>/<file name>` and peeked, scrubbed and masked by the same functions production uses, now in `services/route.py`. A document is right when both its type and its source account match what was posted. 41 documents, January–November.
   - **The router's source-account rule was wrong for mortgages**: it said to match "the loan account", which would have booked principal against Mortgage Payable on both sides. The source account is the fixed side of every entry (the paying account for a mortgage); the prompt now says so, and `settle_mortgage_source` keeps a mortgage on an asset account.
   - **Sweep** (6 models × 11 months × 3, about $0.50): type right on every document for every model; all misses were blank accounts, never wrong ones. Gemini 3.5 Flash-Lite 100%, Gemini 3.1 Flash-Lite 97.6%, GPT-5.4 Mini 95.9%, GPT-6.1 Terra 92.7%, Haiku and GPT-6 Luna 89.4%. **The router stays on Haiku**: [source accounts and transfers](completed/source-accounts-and-transfers.md) takes the account from the books first, which leaves the router only new kinds of document.
   - **Paystubs, early (#89):** a one-off replay of the 11 posted paystubs, 3 times on Haiku, matches every posted row after a prompt fix. The extractor eval should start from it.
   Extractor evals built 2026-12-21 (branch `feat/evals-extractors`):
   - **`python -m evals.run paystub|mortgage|schema_mapper --originals <folder>`**, one case per document. `--dry-run` builds the cases and calls no model. Paystubs and mortgage statements go through `parse.prepare` and `parse.extract`, with only the model swapped.
   - **Cases:** 11 paystubs (347 rows), 7 mortgage statements (21 rows; February's has nothing posted, so no answer key), 22 exports (831 rows).
   - **A row is right when date, amount and account match.** The account is what today's `paystub_mapping` gives the posted label: HSA contributions moved accounts during the year, which isn't the model's doing.
   - **Schema mapper:** production only asks it about a header the alias lists don't know, and no original has one. The eval asks it about the known ones and checks its rows against theirs.
   - **A missed, invented or misread row, or a paystub that doesn't balance, rules a model out** in the pick, as a failed call does.
   - Not scored: the mortgage's `principal_balance` (nothing posted to check it against) and the PDF statement extractor (unused).
   - **Case inputs no longer go to Logfire.** `pydantic_evals` puts them on its trace spans; the classifier and router runs of 2026-12-21 sent theirs before this was fixed. Its spans are now suppressed, and agent runs are still traced without content.
   - **Haiku baseline** (1 pass, about 2 cents): paystubs 347 of 347 rows right, mortgages 21 of 21, no retries and no failures, $0.002 a month for both. **Both stay on Haiku, without a sweep**: it's already the cheapest model in the catalog and nothing can score higher.
   - The schema mapper hasn't been run: production has never needed it on these layouts.
   Month replay built 2026-12-21 (branch `feat/evals-replay`):
   - **`python -m evals.run replay --originals <folder>`** runs production's own `close.ingest` on a past month: routing, extraction, transfer matching and classification. The latest 3 closed months by default, or `--months`.
   - **Each month gets its own copy of the local database**, rewound to the day its documents were uploaded, so it can't see its own answers or later months. The database itself is only read, a non-local one is refused, and the copies are dropped at the end. Stop the dev server first: Postgres won't copy a database in use.
   - **It takes no model options.** It runs the app as it is: run it on `main` and on the branch, and compare.
   - **Baseline, September–November** (1 pass, $0.05 a month, 35 seconds):

     | Month | Rows | Right | Wrong account | Of those, not flagged | Missed | Extra |
     |---|---|---|---|---|---|---|
     | 2026-09 | 98 | 90.8% | 9 | 0 | 0 | 1 |
     | 2026-10 | 112 | 80.4% | 22 | 8 | 0 | 5 |
     | 2026-11 | 106 | 86.8% | 14 | 9 | 0 | 3 |
     | All | 316 | 85.8% | 45 | 17 | 0 | 9 |

     Every document was routed and parsed, every paystub and mortgage row is right, and no row was missed. The wrong accounts are all bank and card rows, so the classifier is the target for step 4. "Extra" rows are in the files but were never posted. One pass doesn't show the run-to-run noise: run `main` more than once before judging a small difference.
4. **`improve-agents` skill.** Miss grouping, tool-usage counts from Logfire, the held-out and regression checks, and the PR with before/after. The first run's target is the classifier (close step 5b).
   Built 2026-12-21 (branch `feat/improve-agents-skill`): the skill, `python -m evals.compare` (what a change fixed and broke, held-out months apart), and [agent-attempts.md](../agent-attempts.md), the log of what was tried.
   - **First attempt dropped:** flagging split merchants by name rather than by full description caught nothing on January–August.
   - Left: a first fix that proves itself, and one that's structural.
5. **Reconciliation analyzer (optional).** Replay months with your hand-made adjusting entries removed and check that the analyzer names the same account and cause.

## How we'll know it works

- One command prints, per agent, each model's accuracy, cost and time over the replayed months.
- Each agent runs on the cheapest model that meets the best score, and staging matches what the eval predicted.
- At least one fix found by `improve-agents` is merged and improves the held-out months. At least one of those fixes is structural: an agent, skill or tool added or deleted.
- After step 0, the classifier's accuracy for any month is a single query.

## Order with the close workflow

Both are in the backlog. If both are picked up: close 0a (scrubbing) comes first, since evals send a lot of real data to models; then evals steps 0–2, which then measure close steps 5a and 5b instead of a by-hand count on staging.

## Left to do

- [x] 0. Keep the AI's suggestion (migration `fa29f98b9ed4`)
- [x] 1. Harness and classifier eval (baseline: 61.7% on model rows, 76.5% overall)
- [x] 2. Classifier model sweep (cheapest that meets the best), per-agent model map: merged 2026-12-21, GPT-6.1 Terra; staging card run classified with Terra, Walmart rows flagged; split threshold set to 90%. On prod 2026-12-21
- [x] 3. Router and extractor evals, month replay: router eval built and swept (Haiku stays); Haiku reads every paystub and mortgage row right (stays); replay baseline 85.8% of rows right, September–November
- [ ] 4. `improve-agents` skill (edit, add, delete agents, skills, tools): skill and compare tool built, first attempt dropped; a proven fix is left
- [ ] 5. Reconciliation analyzer eval (optional)
