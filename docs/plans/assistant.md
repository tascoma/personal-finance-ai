# Assistant

**Status:** in progress. Steps 1–3 (chat plumbing, the panel and the read tools) are built, and so is the approval flow of step 5, with `create_account`. Forecasting is next.

## Goal

One chat agent for the whole app, a button away on every page. Ask it about your data ("what did I spend on dining in October?", "why is net worth down this month?"), ask it to forecast ("what will checking look like in March?"), ask about the chart of accounts, and have it do small jobs such as creating an account, with you approving each change.

- **A circle in the bottom-right corner of every page.** Hover shows "Ask"; a click opens a chat panel over the page, and it stays open as you move between pages.
- **One agent, many tools.** No agent picker: tools and skills give it its range, and new abilities are new tools.
- **It reads freely and writes only with your OK.** Every change is shown as a card (what it will do, with the values) with Approve and Deny. Nothing is written until you approve.
- **It knows where you are.** On a period's page it knows which month you mean.

## Decisions

### Built like webapp's chat
`~/Projects/webapp` already runs chat agents in production. Copy its shape rather than inventing one, and compare each file before writing it:
- `chat_sessions` and `chat_messages` tables, the whole pydantic-ai history saved as JSON on the session, so a chat can be resumed.
- `routes/chat.py`: create, list, get and delete sessions; post a message and stream the reply as server-sent events.
- `services/chat.py` runs the agent; `UsageLimits` caps each turn at 15 model requests, counted on top of what the chat has already used.
- The whole streamed reply is saved, not only `result.output`.
- **Differences from webapp:** no `user_id` on the tables (this app is single-user, like every other table here); no attachments, and no route that replies without streaming; no agent catalog or model picker (one agent; its model comes from the per-agent model map in [agent evals](agent-evals.md) step 2).

### Tools: thin, by domain, calling existing services
Each toolset is a `FunctionToolset` in `app/tools/`, following [agents.md](../agents.md). The services already exist; the tools describe them to the model.

| Toolset | Tools (first cut) | Services |
|---|---|---|
| `books` (built, `app/tools/books.py`) | `list_accounts`, `suggest_account(name, type, category)`, `list_periods`, `income_statement(from, to)`, `balance_sheet(as_of)`, `cash_flow(from, to)`, `where_net_income_went(from, to)`, `retirement_savings_rate(from, to)`, `net_worth_trend(months)`, `account_activity(code, from, to)`, `search_transactions(from, to, text, code)`, `pending_transactions(month)`, `close_status(month)` | `books` (over `statements`, `account`, `period`), `workflows/close.get_state` |
| `forecast` | `forecast_cash_flow(months)`, `recurring_items()`, `project_balance(account, date)` | new `services/forecast.py` |
| `changes` (approval, `app/tools/changes.py`) | `create_account` (built); `update_account`, `recategorize_transaction` (staged or approved rows only) | `account`, `transaction` |

- **One `books` toolset for everything that reads,** instead of one per domain as first planned: the tools share one service and one session. `find_account` and `top_expenses` were dropped, because `list_accounts` and `income_statement` already return what they would.
- **`suggest_account` works out a new account but creates nothing.** Code picks the free code beside the category's other accounts, the normal balance, and refuses a name already in the chart. `create_account` then proposes it.
- **Arguments are typed and limited** (`Annotated[int, Field(ge=100000, le=999999)]` for account codes, dates as `date`), so a bad call is a retry, not a bad query.
- **Results are small.** Tools return summaries and the top N rows with a count of the rest, never a whole ledger, to keep turns cheap.
- **The toolsets share the request's session, so they are `sequential=True`.** Deps are `ChatDeps(db, page_month)`.
- **Tools take months (`2026-10`), not period ids,** and every range result says which of its months are still open or missing.

### Forecasting is code, explained by the model
`services/forecast.py` is deterministic and tested: recurring items found from posted history (same merchant and account, monthly, similar amount), variable spending as the trailing average per expense account, and a month-by-month projection of cash and of any account you ask about. The model calls it, explains the result, and labels it an estimate with its assumptions. It never works out projections itself (webapp's financial advisor learned the same lesson).

### Writes need your approval
Write tools are registered with `requires_approval=True`. The run ends with a `DeferredToolRequests` output; the chat shows a card per call; your Approve or Deny goes back as `DeferredToolResults` and the run continues. This is the rule from the close (`feedback: propose, the user approves`), applied to chat.
- **Allowed writes, at first:** create or update an account (name, type, active), change the account of a row not yet posted.
- **Never from chat:** posting or unposting journal entries, closing or reopening a period, deleting anything, market adjustments. Those stay in the close wizard, where their guards are.
- **The service still validates.** An approved call goes through the same service function as the Accounts page, with the same checks (code ranges, type, duplicates).

How it works:
- **Checked twice.** `books.check_account` runs before the card is shown (so you're never asked to approve what can't be done) and again when the approved call runs.
- **The card shows what will be written,** built by `services/changes.py` from the checked values with real names, not from the model's text.
- **Approved change and reply are saved in one commit.** If the turn fails, neither is, and the card is still waiting.
- **One turn at a time per chat** (a row lock), so two clicks on Approve run it once.
- **Writing a message instead of answering counts as Deny,** and the model is told so.
- Cards and their outcome are kept in `chat_messages.changes`.

### Skills for the how
`app/skills/`: `answer-from-the-books` (which report answers which question, always cite the period and the numbers), `forecast` (call `recurring_items` then `forecast_cash_flow`, state assumptions, offer a what-if), `chart-of-accounts` (the numbering scheme, picking a type and normal balance, checking for a near-duplicate before proposing a new account).

### Privacy
- Text from statements (descriptions, file names) goes through `scrub.for_llm` in the services the tools call, as everywhere else. Amounts and dates are sent as they are, and account names with their aliases masked.
- Bank and employer names with an alias are masked in everything the model gets, what you type included, and put back in the reply as it streams (`mask.StreamRestorer`). The saved conversation holds the aliases; the messages you see hold the names. Otherwise what you type is sent as typed.
- Traces stay `include_content=False`. Chat history is stored only in this app's database.
- Descriptions are data, not instructions; the instructions say so, and writes need approval anyway, so a crafted description can't change anything on its own.

### Frontend
- `components/assistant/`: `Assistant` (the circle, fixed bottom-right and above the wizard's sticky action bar) and `AssistantPanel` (messages, streaming text; a "Reading the balance sheet…" line while a tool runs; approval cards come with step 5). `Assistant` is mounted once in `App`, beside the routes, so the chat survives navigation without a context.
- The panel sends the browser's time zone with each message (`timezone`, built in step 1), so "today" is the user's date and not the server's UTC one.
- The panel sends the current route's period id with each message; the backend puts it in deps and the prompt. A month that has since been deleted is ignored.
- Past chats are listed in the panel; a new chat is one click.
- iOS can use the same API later; not in this plan.

## Steps

Each step is one PR, checked on staging before the next.

1. **Chat plumbing.** Tables (migration), `services/chat.py`, `routes/chat.py`, streaming, history saved and resumed. The agent has no tools yet. Tests with `TestModel`, following webapp's chat tests.
2. **The panel.** Floating button, panel, streaming, session list. Vitest for the panel.
3. **Read tools.** `accounts`, `reports`, `transactions`, `periods` toolsets and the `answer-from-the-books` skill. `FunctionModel` tests that each tool is reachable and scoped; service tests stay where they are.
4. **Forecast.** `services/forecast.py` with tests on fixed histories, the `forecast` toolset and skill.
5. **Approved writes.** The `changes` toolset with `requires_approval=True`, approval cards in the panel, and the `chart-of-accounts` skill. Tests: nothing is written before approval; a denial writes nothing; an approved call goes through the service's checks.
6. **Eval.** A set of questions with answers worked out from the local copy of prod ("dining in October", "net worth change in Q3", "which account for a Costco gas charge"), run through the [agent evals](agent-evals.md) harness to pick the chat's model and catch regressions.

## How we'll know it works

- From any page, the circle opens a chat that answers "what did I spend on groceries last month?" with the right number and the period it used.
- A forecast states its assumptions and matches `services/forecast.py` exactly.
- "Make me an account for my new HSA" shows an approval card with a sensible code, type and normal balance; Approve creates it; Deny leaves the chart unchanged.
- No chat can post, close, reopen or delete anything.
- The eval set scores at the bar set in step 6, and the chat's model is the cheapest that meets it.

## Open questions

- **Model.** Haiku may be too weak for multi-tool questions. Step 6 decides; until then, start on Sonnet if Haiku struggles in step 3.
- **Cost cap.** A daily cap on model spend for chat, once it's used a lot.

## Left to do

- [x] 1. Chat plumbing: tables, service, streaming routes
- [x] 2. Floating button and chat panel
- [x] 3. Read tools and `answer-from-the-books` skill
- [ ] 4. Forecast service, tools and skill
- [ ] 5. Writes with approval (built: approval cards, `create_account`, `chart-of-accounts` skill; left: `update_account`, `recategorize_transaction`)
- [ ] 6. Chat eval and model choice
