# Model gateway

**Status:** done. Merged in PR #45 on 2026-12-19 and deployed to both backends; a staging parse was traced in Logfire on 2026-12-19.

## Goal

Every agent calls its model through Pydantic AI Gateway, as webapp does, and runs are traced to Logfire without their content.

## Decisions

- Model names look like `gateway/<provider>:<model>` and are built by `get_model()` in `app/agents/models.py`. A name that doesn't start with `gateway/` is refused.
- One model for every agent: `AGENT_MODEL` in `app/agents/models.py`, not in settings. There's no model picker, because there's no chat.
- Agents are built without a model; `run_agent` passes one per run. Importing an agent needs no key, and a missing key surfaces as `AgentError`.
- Traces leave out prompts, replies and exception text (`include_content=False`). Statements hold account numbers and income. `tests/test_tracing.py` checks this.

## Left to do

- [x] Merge and deploy (PR #45). Both backends deploy `main` today, so prod got it too.
- [x] `PYDANTIC_AI_GATEWAY_API_KEY` and `LOGFIRE_TOKEN` set on both Render backends; the new services never had `ANTHROPIC_API_KEY`.
- [x] Parse one statement on staging and see its trace in Logfire. Done 2026-12-19: a paystub parsed through `gateway/anthropic:claude-haiku-5-5` (30 transactions); both agent runs are in Logfire under `Staging`, via `gateway-us.pydantic.dev`, with message parts but no content.
