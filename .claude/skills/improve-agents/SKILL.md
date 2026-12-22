---
name: "improve-agents"
description: "Find a pattern in the agents' mistakes, build the smallest fix, and prove it on held-out months before opening a PR"
---

Improve the app's agents from their measured mistakes. The user merges the PR or doesn't; nothing changes by itself. Run commands from `backend/`. Background: `docs/plans/agent-evals.md`, `docs/agents.md`.

## Rules
- **Ask before a paid run**, with its estimated cost. A replayed month costs about $0.05; the full classifier eval about $0.05 per month and pass. Offline checks on saved misses are free: do those first.
- **Never read the held-out misses while working on a fix.** The latest 3 closed months are held out. If they have been read (see "Months already read" in `docs/agent-attempts.md`), say so in the PR and don't call them a clean test.
- **One weakness, one change, one PR.**
- **Only approved providers** (`evals/models.py`). Never put transaction rows in a commit, PR or doc: patterns and counts only.

## Steps

### 1. Measure
Read `docs/agent-attempts.md` first. Then use the newest misses files in `evals/out/` if the agent hasn't changed since, or run the eval:

```bash
uv run python -m evals.run classifier --repeat 3
uv run python -m evals.run router --originals <folder> --repeat 3     # also paystub, mortgage, schema_mapper
```

Group the misses **of the months being worked on** by merchant, expected and given account, and whether the row was flagged. An unflagged wrong row costs most: nobody is told to look at it.

For how often each agent calls each tool, query Logfire (project `personal-finance-ai`):

```sql
SELECT attributes->>'gen_ai.agent.name' AS agent, attributes->>'gen_ai.tool.name' AS tool, count(*) AS n
FROM records WHERE attributes->>'gen_ai.tool.name' IS NOT NULL
GROUP BY attributes->>'gen_ai.agent.name', attributes->>'gen_ai.tool.name' ORDER BY n DESC
```

### 2. Pick one weakness and the smallest change
In order of preference: code instead of a model, a skill or instruction edit, a tool change, then adding, merging or deleting an agent. Skip mistakes no change could fix, such as one-off merchants or a store whose rows only the receipt explains; flagging those is the fix.

If the change can be checked on saved results (a flag rule, a history rule), do that first. If it doesn't help there, go to step 5 and log it as dropped.

### 3. Build it
On a branch, in a worktree if other work is open, with tests, following `docs/agents.md`.

### 4. Prove it
Run the same eval with the same `--repeat` before and after, check that both show 0 under `fail`, then:

```bash
uv run python -m evals.compare evals/out/<before>.json evals/out/<after>.json --held-out <YYYY-MM>
```

Keep it only if all of these hold:
- The held-out months improve by more than the run-to-run spread (`± run`).
- It breaks clearly less than it fixes. The PR lists what broke, as patterns.
- **Structural changes** (an agent, skill or tool added, deleted, merged or split) also hold up in the month replay, run on `main` and on the branch. A deletion must score the same or better:
  ```bash
  uv run python -m evals.run replay --originals <folder>     # stop the dev server first
  ```

Then rerun the model sweep for the agent that changed: a better prompt can let a cheaper model meet the bar.

### 5. Log and open the PR
Add a row to `docs/agent-attempts.md` whether it was kept or dropped, and add any held-out months whose misses were read. The PR has the before and after table, the cost change, what was added or deleted, and what it broke.
