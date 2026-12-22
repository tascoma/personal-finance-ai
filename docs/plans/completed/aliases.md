# Aliases

**Status:** done. In `main` (#83) and on prod since 2026-12-21, with the aliases added on staging and prod. Came before [agent evals](../agent-evals.md) step 2, the first time statements go to OpenAI and Google.

## Goal

A model never learns who a statement is about or where it came from. The scrubber already removes your name, address and account numbers. This plan hides the rest: **the institutions** (bank, card issuer, brokers) and **your employer**, which today reach every model in two ways:

- **Statement text.** Account names are `keep_terms`, so "Bank OZK" survives the scrub on purpose: the router matches a statement to its account by that name.
- **Account names.** The chart of accounts goes to the classifier, router and reconciliation analyzer as it is (`Checking – Bank OZK`, `EJ – Roth IRA`, `Merrill – ASPP`, `Fidelity – RSUs`, `Coinbase – Crypto`), and history results carry account names too.

Merchants (Walmart, Shell) stay: they're the classifier's signal, and they describe who you buy from, not who you are. Location (city and state) stays too, by your choice on 2026-12-21.

## Decisions

### Stable aliases, not blanks
Each name gets a fixed alias: `Bank OZK → Bank A`, `Edward Jones`, `EJ → Broker A`, your employer `→ Employer A`. The same alias goes into the statement text and the account names, so the router still matches "Bank A" to "Checking – Bank A", and the classifier can still tell your card from your checking account. Blanking them out would break both.

An alias is a word plus a capital letter (`Bank A`, `Broker B`, `Employer A`), never a plain word. "Employer" alone is everyday paystub text ("Employer contribution"), and turning it back would put the real name into every such line. The API refuses an alias that isn't of that form.

### In the `terms` table, as a third kind
`terms` gains `kind = 'alias'` and an `alias` column (null for names and numbers). You add them on the Accounts page beside the private terms: the name, and what to call it. Several names can share an alias ("Edward Jones", "Edward D Jones", "EJ"). Add the short forms too: file names carry them ("ozk_jan.pdf"), and only a name on the list is aliased. A name may be two letters ("EJ"), since matching is whole-word. Matching is case-insensitive and whole-word, longest first, with spaces optional, as for private names.

Turning an alias back is exact-case and whole-word, and goes to one name: the **first one added** for that alias (the Accounts page shows it as the main name). So "Broker A" always comes back as "Edward Jones", never sometimes "EJ".

### A masker beside the scrubber: `app/services/mask.py`
Like `scrub.py`: plain functions, no DB, no network; callers load the aliases (`term_service.load_aliases`) and pass them in.
- `mask.for_llm(text, aliases)` swaps each name for its alias.
- `mask.restore(value, aliases)` swaps aliases back to the main name, exact-case and whole-word, in a string or in an agent's structured output (models, dataclasses, lists, dicts), returning a copy.

The rule, as for scrubbing: **every agent run masks its prompt and restores its output, and a tool masks what it returns where it scrubs it.** Seven runs: router (`close.py`), reconciliation, classify, schema mapper, and the paystub, mortgage and statement extractors (`parse.py`, where `llm_text` is masked right after it's scrubbed), plus the classifier eval.

Tool results are masked at load, where they're scrubbed: `history.load` (descriptions and account names) and `account_activity` (the reconciliation tools' descriptions and file names). A tool's arguments come from the model, so `past_classifications` restores the merchant it's given (`ClassifierDeps.aliases`) and searches the real descriptions.

`get_model` is unchanged. Instructions are fixed text in the code, which never holds real names, so they aren't masked.

### Not covered
- **A new tool or prompt that forgets to mask.** The same discipline as scrubbing: anything new that sends text masks it. The [assistant](../assistant.md)'s tools will need it.
- **Retry messages** echo the model's own (masked) output, so they need nothing.
- **Traces** already leave out content (`include_content=False`).

### Proving it costs nothing
The classifier eval runs with and without aliases (`--no-aliases`); accuracy must not drop. The router eval (agent evals step 3) checks the same for routing.

## Steps

One PR.

1. Migration: `terms.alias`, the `kind` check gains `'alias'`; `term_service.load` leaves aliases out, and `term_service.load_aliases` returns them oldest first.
2. `app/services/mask.py`: `for_llm` and `restore`. All seven agent runs mask their prompt and restore their output; history and the ledger tools mask what they return; so does the eval.
3. `/api/terms` and the Accounts page: add an alias (name and alias), list and delete. The alias must be a word plus a capital letter; the first name added for an alias is its main name.
4. Tests: masking is case-insensitive, whole-word and spaces-optional ("EJ" not in "PROJECT"); restoring is exact-case, goes to the main name and leaves "Employer contribution" alone; `restore` walks structured outputs; a classify run's prompt and tool results carry no real institution names while the history tool searches real ones; the router sees "Checking – Bank A" in both the accounts and the digest; a PDF statement's prompt is masked and its rows are saved with real names; ledger tool text is masked.
5. Add the aliases on staging and prod (by hand on the Accounts page; prod after a check-in), run the classifier eval with and without aliases, and parse a statement on staging.
   Steps 1–4 are done (#83). Of step 5: the aliases are on staging, with the card account renamed to end in its last 4 so the router can match its export, and the eval with aliases is within noise of the run without (none of the rows that differ mention a masked name). Prod has the same aliases and rename since 2026-12-21.

   Add aliases one at a time (the Accounts page does). Names added in one transaction share a timestamp, which leaves "first one added" undefined; prod's were given distinct ones.

## How we'll know it works

- With your aliases added, no prompt to any model contains an institution's or the employer's name. A test checks every agent's request parts against the alias list.
- The router still picks the right account for every statement on staging.
- The classifier eval's accuracy with aliases is within noise of the run without.
