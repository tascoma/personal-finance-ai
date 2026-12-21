"""The router eval: one case per closed period, its documents in one call, as in production.

Each document is read from the originals folder (`<folder>/<MM>_<Month>/<file name>`), peeked,
scrubbed and masked exactly as `close` does, and nothing is written to disk. The answer key is the
type and source account each document ended up with. A mortgage statement's source account goes
through `settle_mortgage_source`, as in production, with only earlier periods to draw on.
"""

import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, fields
from datetime import date
from pathlib import Path
from typing import Any

from pydantic_evals import Case
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.models import get_model
from app.agents.router import router_agent
from app.models.document import Document
from app.models.period import Period
from app.services import mask
from app.services import parse as parse_service
from app.services import route as route_service
from app.services.parse import ParseError, decode

logger = logging.getLogger(__name__)

NOT_ROUTED = ("opening_balances", "manual")

Plan = tuple[str, int | None]  # (document type, source account)


@dataclass
class RouterInputs:
    period_start: date
    prompt: str  # scrubbed and masked, as sent
    account_types: dict[int, str]
    paid_from: int | None  # the last mortgage payer before this period
    aliases: mask.Aliases = ()
    names: dict[str, str] = field(default_factory=dict)  # id -> scrubbed file name


@dataclass
class RouterKey:
    expected: dict[str, Plan]


@dataclass
class RouterRun:
    plans: dict[str, Plan] = field(default_factory=dict)
    failed: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0


RouterCase = Case[RouterInputs, Any, RouterKey]


def _month_folder(folder: Path, month: date) -> Path | None:
    return next(iter(sorted(folder.glob(f"{month.month:02d}_*"))), None)


async def router_cases(
    db: AsyncSession, folder: Path, months: Sequence[date] | None = None
) -> tuple[list[RouterCase], list[str]]:
    """Cases for closed periods, oldest first, and the documents whose file wasn't found."""
    choices, by_code = await route_service.load_account_choices(db)
    account_types = {code: a.account_type for code, a in by_code.items()}
    ctx = await parse_service.load_context(db)
    rows = (
        await db.execute(
            select(Document, Period)
            .join(Period, Period.period_id == Document.period_id)
            .where(Period.status == "closed", Document.document_type.not_in(NOT_ROUTED))
            .order_by(Period.period_start, Document.created_at)
        )
    ).all()

    by_period: dict[date, list[Document]] = {}
    missing: list[str] = []
    for doc, period in rows:
        if months and period.period_start not in months:
            continue
        by_period.setdefault(period.period_start, []).append(doc)

    cases: list[RouterCase] = []
    for start, docs in by_period.items():
        month_dir = _month_folder(folder, start)
        found, digests = [], []
        for doc in docs:
            path = month_dir / doc.file_name if month_dir else None
            if path is None or not path.is_file():
                missing.append(f"{start:%Y-%m} {doc.document_type}")
                continue
            try:
                decoded = decode(path.read_bytes(), doc.file_name)
            except ParseError as exc:
                decoded = exc
            digests.append(route_service.build_digest(doc, decoded, ctx.keep_terms, ctx.redact_terms))
            found.append(doc)
        if not found:
            continue
        inputs = RouterInputs(
            period_start=start,
            prompt=mask.for_llm(route_service.routing_prompt(digests, choices), ctx.aliases),
            account_types=account_types,
            paid_from=await route_service.last_mortgage_payer(db, start),
            aliases=ctx.aliases,
            names={str(d.document_id): g.file_name for d, g in zip(found, digests, strict=True)},
        )
        key = RouterKey({str(d.document_id): (d.document_type, d.source_account_code) for d in found})
        cases.append(Case(name=f"{start:%Y-%m}", inputs=inputs, metadata=key))
    return cases, missing


async def route_month(inputs: RouterInputs, model_name: str) -> RouterRun:
    """One router call for the month. A failure is counted, not raised."""
    run = RouterRun()
    started = time.perf_counter()
    try:
        result = await router_agent.run(inputs.prompt, model=get_model(model_name))
    except Exception:
        logger.exception("router failed (%s, %s)", inputs.period_start, model_name)
        run.failed = 1
        return run
    plan = mask.restore(result.output, inputs.aliases)
    for step in plan.steps:
        step = route_service.settle_mortgage_source(step, inputs.account_types, inputs.paid_from)
        run.plans[str(step.document_id)] = (step.resolved_type, step.resolved_source_account_code)
    run.input_tokens = result.usage.input_tokens
    run.output_tokens = result.usage.output_tokens
    run.seconds = time.perf_counter() - started
    return run


@dataclass
class RouterCounts:
    docs: int = 0
    type_right: int = 0
    source_right: int = 0
    both_right: int = 0
    missing: int = 0  # documents the router left out of its plan

    def __add__(self, other: "RouterCounts") -> "RouterCounts":
        return RouterCounts(**{f.name: getattr(self, f.name) + getattr(other, f.name) for f in fields(self)})

    def rates(self) -> dict[str, float]:
        def rate(n: int) -> float:
            return n / self.docs if self.docs else 0.0

        return {"type": rate(self.type_right), "source": rate(self.source_right), "both": rate(self.both_right)}


def score(run: RouterRun, key: RouterKey) -> RouterCounts:
    c = RouterCounts()
    for doc_id, (want_type, want_source) in key.expected.items():
        c.docs += 1
        got = run.plans.get(doc_id)
        if got is None:
            c.missing += 1
            continue
        type_ok, source_ok = got[0] == want_type, got[1] == want_source
        c.type_right += type_ok
        c.source_right += source_ok
        c.both_right += type_ok and source_ok
    return c


def misses(inputs: RouterInputs, run: RouterRun, key: RouterKey) -> list[dict]:
    out = []
    for doc_id, want in key.expected.items():
        got = run.plans.get(doc_id)
        if got != want:
            out.append({
                "month": f"{inputs.period_start:%Y-%m}",
                "file_name": inputs.names.get(doc_id),
                "expected": list(want),
                "got": list(got) if got else None,
            })
    return out
