"""Run an agent eval against the local database, through the gateway.

Usage (from backend/):
    uv run python -m evals.run classifier
    uv run python -m evals.run classifier --models gateway/anthropic:claude-haiku-5-5 --months 2026-10,2026-11
    uv run python -m evals.run classifier --models catalog --screen      # screen every candidate
    uv run python -m evals.run classifier --models a,b,c --repeat 3      # confirm the top ones
    uv run python -m evals.run router --originals ~/path/to/source/documents
    uv run python -m evals.run paystub --originals ~/path/to/source/documents
    (also: mortgage, schema_mapper)
    uv run python -m evals.run replay --originals ~/path/to/source/documents

The router and extractor evals read each document from the originals folder (one `MM_Month`
folder per month, or set EVALS_ORIGINALS). The router is scored on the document type and source
account it picks, an extractor on the rows it reads. `--dry-run` builds the cases, prints the
count and stops before any model is called.

`replay` runs whole months through production's ingest, each on its own rewound copy of the local
database, and scores the rows it would post (the latest 3 months unless --months says otherwise).
It uses the models the app uses: run it on `main` and on a branch to judge a structural change.

A sweep screens every model in `evals/models.py` on the 2 latest months, then confirms the top
few on every month, several times. With --repeat, the summary shows each model's spread across
runs and picks the cheapest model whose score is within that noise of the best.

Runs cost money and send scrubbed statement text to each model's provider, so they're by hand,
never in CI. Prints a table per model and a pooled summary, and writes each model's misses
(scrubbed descriptions only) to evals/out/, which is gitignored.
"""

import argparse
import asyncio
import json
import os
import re
import statistics
from datetime import date, datetime
from functools import partial
from pathlib import Path

import logfire
from pydantic_evals import Dataset

from app.agents.models import AGENT_MODELS, CLASSIFIER_MODEL, MODEL_CONCURRENCY, ROUTER_MODEL
from app.core.config import get_settings
from app.core.tracing import setup_tracing
from app.databases.session import SessionLocal, engine
from evals import extractors as extractor_eval
from evals import models as catalog
from evals import replay as replay_eval
from evals import router as router_eval
from evals.build import classifier_cases
from evals.classifier import ClassifierRun, ClassifierScore, Counts, classify_month, misses, score

OUT_DIR = Path(__file__).parent / "out"


def _month(value: str) -> date:
    return datetime.strptime(value, "%Y-%m").date()


def trace_agents_only() -> None:
    """Trace agent runs as the app does, without pydantic_evals' own spans: those carry each
    case's inputs, which hold raw rows, the private terms and the real names behind aliases."""
    logfire.suppress_scopes("pydantic-evals")
    setup_tracing(get_settings())


SCREEN_MONTHS = 2
_PASS = re.compile(r"\[(\d+)/\d+\]$")


async def run_classifier(
    models: list[str],
    months: list[date] | None,
    repeat: int,
    aliases: bool = True,
    screen: bool = False,
) -> None:
    async with SessionLocal() as db:
        cases, inactive = await classifier_cases(db, months)
    await engine.dispose()
    if not cases:
        raise SystemExit("No posted statement rows in the database for those months.")
    if screen:
        cases = cases[-SCREEN_MONTHS:]  # oldest first, so these are the latest
    if not aliases:
        for case in cases:
            case.inputs.aliases = ()
    rows = sum(len(c.inputs.rows) + len(c.inputs.matched) for c in cases)
    print(f"{len(cases)} months, {rows} rows ({inactive} left out: posted to an inactive account)")
    used = len(cases[0].inputs.aliases)
    print(f"Aliases: {used} names" if used else "Aliases: off")

    dataset = Dataset(name="classifier", cases=cases, evaluators=[ClassifierScore()])
    OUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    summary = []
    for model in models:
        # One limit across all months, so a sweep has at most MODEL_CONCURRENCY calls in flight.
        limit = asyncio.Semaphore(MODEL_CONCURRENCY)
        report = await dataset.evaluate(
            partial(classify_month, model_name=model, limit=limit),
            name=model,
            repeat=repeat,
            progress=False,
        )
        report.print(include_input=False, include_output=False, include_durations=True)

        total, seconds, failed, wrong = Counts(), 0.0, 0, []
        tokens_in = tokens_out = 0
        passes: dict[str, Counts] = {}
        for case in report.cases:
            run: ClassifierRun = case.output
            counts = score(case.inputs, run, case.metadata)
            total += counts
            m = _PASS.search(case.name)
            passes[m.group(1) if m else "1"] = passes.get(m.group(1) if m else "1", Counts()) + counts
            tokens_in += run.input_tokens
            tokens_out += run.output_tokens
            seconds += run.seconds
            failed += run.failed_batches
            wrong += misses(case.inputs, run, case.metadata)
        priced = catalog.cost(model, tokens_in, tokens_out)
        # Per month replayed, so screened and confirmed runs compare.
        cost = float(priced) / (len(cases) * repeat) if priced is not None else None
        for case in report.failures:
            print(f"  {case.name} failed: {case.error_message}")
            failed += 1
        name = model.removeprefix("gateway/").replace(":", "_").replace("/", "_")
        name += "" if aliases else "-no-aliases"
        (OUT_DIR / f"{stamp}-classifier-{name}.json").write_text(json.dumps(wrong, indent=1))
        per_pass = [p.rates()["model_accuracy"] for p in passes.values()]
        summary.append((model, total, cost, seconds, failed, per_pass))

    print(f"\nPooled over {len(cases)} months x {repeat} (misses in {OUT_DIR}/{stamp}-*):")
    print(f"{'model':45} {'rows':>5} {'all':>6} {'model':>6} {'± run':>6} {'hist':>6} {'conf':>6} "
          f"{'flag':>6} {'miss':>5} {'$/month':>8} {'secs':>6} {'fail':>4}")
    for model, c, cost, seconds, failed, per_pass in summary:
        r = c.rates()
        cost_text = f"{cost:8.4f}" if cost is not None else "       ?"
        print(f"{model:45} {c.rows:5} {r['accuracy']:6.1%} {r['model_accuracy']:6.1%} "
              f"{_spread(per_pass):6.1%} {r['history_accuracy']:6.1%} {r['confident_accuracy']:6.1%} "
              f"{r['flagged']:6.1%} {c.missing:5} {cost_text} {seconds:6.0f} {failed:4}")
    if repeat > 1 and len(summary) > 1:
        print(pick(summary))


async def run_router(
    models: list[str], months: list[date] | None, repeat: int, originals: Path, screen: bool = False
) -> None:
    async with SessionLocal() as db:
        cases, missing = await router_eval.router_cases(db, originals, months)
    await engine.dispose()
    if not cases:
        raise SystemExit(f"No documents from closed periods found in {originals}.")
    if screen:
        cases = cases[-SCREEN_MONTHS:]
    docs = sum(len(c.metadata.expected) for c in cases)
    print(f"{len(cases)} months, {docs} documents ({len(missing)} without a file: {', '.join(missing) or 'none'})")

    dataset = Dataset(name="router", cases=cases)
    OUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    summary = []
    for model in models:
        report = await dataset.evaluate(
            partial(router_eval.route_month, model_name=model),
            name=model,
            repeat=repeat,
            max_concurrency=MODEL_CONCURRENCY,
            progress=False,
        )
        total, seconds, failed, wrong = router_eval.RouterCounts(), 0.0, 0, []
        tokens_in = tokens_out = 0
        passes: dict[str, router_eval.RouterCounts] = {}
        for case in report.cases:
            run: router_eval.RouterRun = case.output
            counts = router_eval.score(run, case.metadata)
            total += counts
            m = _PASS.search(case.name)
            key = m.group(1) if m else "1"
            passes[key] = passes.get(key, router_eval.RouterCounts()) + counts
            tokens_in += run.input_tokens
            tokens_out += run.output_tokens
            seconds += run.seconds
            failed += run.failed
            wrong += router_eval.misses(case.inputs, run, case.metadata)
        failed += len(report.failures)
        priced = catalog.cost(model, tokens_in, tokens_out)
        cost = float(priced) / (len(cases) * repeat) if priced is not None else None
        name = model.removeprefix("gateway/").replace(":", "_").replace("/", "_")
        (OUT_DIR / f"{stamp}-router-{name}.json").write_text(json.dumps(wrong, indent=1))
        per_pass = [p.rates()["both"] for p in passes.values()]
        summary.append((model, total, cost, seconds, failed, per_pass))

    print(f"\nPooled over {len(cases)} months x {repeat} (misses in {OUT_DIR}/{stamp}-*):")
    print(f"{'model':45} {'docs':>5} {'both':>6} {'± run':>6} {'type':>6} {'source':>6} "
          f"{'left':>5} {'$/month':>8} {'secs':>6} {'fail':>4}")
    for model, c, cost, seconds, failed, per_pass in summary:
        r = c.rates()
        cost_text = f"{cost:8.4f}" if cost is not None else "       ?"
        print(f"{model:45} {c.docs:5} {r['both']:6.1%} {_spread(per_pass):6.1%} {r['type']:6.1%} "
              f"{r['source']:6.1%} {c.missing:5} {cost_text} {seconds:6.0f} {failed:4}")
    if repeat > 1 and len(summary) > 1:
        print(pick(summary))


async def run_extractor(
    extractor: str,
    models: list[str],
    months: list[date] | None,
    repeat: int,
    originals: Path,
    screen: bool = False,
    dry_run: bool = False,
) -> None:
    async with SessionLocal() as db:
        cases, left_out = await extractor_eval.extractor_cases(db, extractor, originals, months)
        await db.rollback()  # terms `prepare` learned
    await engine.dispose()
    if not cases:
        raise SystemExit(f"No {extractor} documents from closed periods found in {originals}.")
    if screen:
        latest = sorted({c.inputs.job.period_end for c in cases})[-SCREEN_MONTHS:]
        cases = [c for c in cases if c.inputs.job.period_end in latest]
    n_months = len({c.inputs.job.period_end for c in cases})
    rows = sum(len(c.metadata.expected) for c in cases)
    print(f"{n_months} months, {len(cases)} documents, {rows} rows (left out: {', '.join(left_out) or 'none'})")
    if dry_run:
        return

    dataset = Dataset(name=extractor, cases=cases)
    OUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    summary, broken = [], {}
    for model in models:
        report = await dataset.evaluate(
            partial(extractor_eval.extract_document, model_name=model),
            name=model,
            repeat=repeat,
            max_concurrency=MODEL_CONCURRENCY,
            progress=False,
        )
        total, seconds, failed, wrong = extractor_eval.ExtractorCounts(), 0.0, 0, []
        tokens_in = tokens_out = 0
        passes: dict[str, extractor_eval.ExtractorCounts] = {}
        for case in report.cases:
            run: extractor_eval.ExtractorRun = case.output
            counts = extractor_eval.score(run, case.metadata)
            total += counts
            m = _PASS.search(case.name)
            key = m.group(1) if m else "1"
            passes[key] = passes.get(key, extractor_eval.ExtractorCounts()) + counts
            tokens_in += run.input_tokens
            tokens_out += run.output_tokens
            seconds += run.seconds
            failed += run.failed
            wrong += extractor_eval.misses(case.inputs, run, case.metadata)
        failed += len(report.failures)
        priced = catalog.cost(model, tokens_in, tokens_out)
        cost = float(priced) / (n_months * repeat) if priced is not None else None
        name = model.removeprefix("gateway/").replace(":", "_").replace("/", "_")
        (OUT_DIR / f"{stamp}-{extractor}-{name}.json").write_text(json.dumps(wrong, indent=1))
        per_pass = [p.rates()["rows"] for p in passes.values()]
        summary.append((model, total, cost, seconds, failed, per_pass))
        broken[model] = total.broken

    print(f"\nPooled over {len(cases)} documents x {repeat} (misses in {OUT_DIR}/{stamp}-*):")
    print(f"{'model':45} {'rows':>5} {'right':>6} {'± run':>6} {'docs':>6} {'label':>5} {'amt':>4} "
          f"{'miss':>5} {'inv':>4} {'unbal':>5} {'retry':>5} {'$/month':>8} {'secs':>6} {'fail':>4}")
    for model, c, cost, seconds, failed, per_pass in summary:
        r = c.rates()
        cost_text = f"{cost:8.4f}" if cost is not None else "       ?"
        print(f"{model:45} {c.rows:5} {r['rows']:6.1%} {_spread(per_pass):6.1%} {r['docs']:6.1%} "
              f"{c.wrong_label:5} {c.wrong_amount:4} {c.missed:5} {c.invented:4} {c.unbalanced:5} "
              f"{c.retried:5} {cost_text} {seconds:6.0f} {failed:4}")
    if repeat > 1 and len(summary) > 1:
        # A missed, invented or misread row rules a model out, as a failed call does.
        print(pick([(m, c, cost, s, f + broken[m], p) for m, c, cost, s, f, p in summary]))


async def run_replay(months: list[date] | None, originals: Path) -> None:
    url = get_settings().database_url
    months = months or await replay_eval.latest_months(url)
    if not months:
        raise SystemExit("No closed periods with documents to replay.")
    results, cost, left_out = await replay_eval.replay(url, originals, months)

    OUT_DIR.mkdir(exist_ok=True)
    out = OUT_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-replay.json"
    out.write_text(json.dumps([m for r in results for m in r.misses], indent=1))
    print(f"\nLeft out: {', '.join(left_out) or 'none'}. Misses in {out}")
    print(f"{'month':8} {'document':20} {'docs':>4} {'stuck':>5} {'rows':>5} {'right':>6} {'account':>7} "
          f"{'silent':>6} {'amt':>4} {'miss':>5} {'extra':>5} {'flag':>5} {'match':>5} {'secs':>5}")

    def line(month: str, document: str, c: replay_eval.ReplayCounts, seconds: float | None = None) -> None:
        right = f"{c.right / c.rows:6.1%}" if c.rows else "     -"
        secs = f"{seconds:5.0f}" if seconds is not None else ""
        print(f"{month:8} {document:20} {c.docs:4} {c.docs_stuck:5} {c.rows:5} {right} {c.wrong_account:7} "
              f"{c.silent:6} {c.wrong_amount:4} {c.missed:5} {c.extra:5} {c.flagged:5} {c.matched:5} {secs}")

    for r in results:
        for document, c in sorted(r.by_type.items()):
            line(f"{r.start:%Y-%m}", document, c)
        line(f"{r.start:%Y-%m}", "all", r.total, r.seconds)
    line("pooled", "all", sum((r.total for r in results), replay_eval.ReplayCounts()))
    print(f"Cost: {f'${cost:.4f}, ${cost / len(results):.4f} a month' if cost is not None else 'unknown'}")


def _spread(scores: list[float]) -> float:
    """One run's noise: the standard deviation across passes, 0 with one pass."""
    return statistics.stdev(scores) if len(scores) > 1 else 0.0


def pick(summary: list) -> str:
    """The cheapest model whose score (model-row accuracy, both-right for the router, rows
    right for an extractor) is within the runs' noise of the best.

    The bar is the best mean minus the larger of the two models' spreads (one standard
    deviation of their pass scores). A model with failed batches never meets it.
    """
    rows = [(m, statistics.mean(p), _spread(p), cost, failed) for m, _, cost, _, failed, p in summary]
    best_model, best, best_spread, *_ = max(rows, key=lambda r: r[1])
    meets = [
        r for r in rows
        if r[4] == 0 and r[3] is not None and r[1] >= best - max(best_spread, r[2])
    ]
    lines = [f"\nBest: {best_model} at {best:.1%} (± {best_spread:.1%})."]
    if not meets:
        return "\n".join([*lines, "No priced model without failures meets the bar."])
    cheapest = min(meets, key=lambda r: r[3])
    lines.append("Meets the bar: " + ", ".join(f"{r[0]} ({r[1]:.1%}, ${r[3]:.4f}/month)" for r in meets))
    lines.append(f"Pick: {cheapest[0]}, the cheapest of those.")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("agent", choices=["classifier", "router", *extractor_eval.EXTRACTORS, "replay"])
    parser.add_argument("--models", help="comma-separated gateway model names, or 'catalog'; default the agent's")
    parser.add_argument(
        "--originals", default=os.environ.get("EVALS_ORIGINALS"), help="folder of original documents (router, extractors)"
    )
    parser.add_argument("--screen", action="store_true", help=f"only the {SCREEN_MONTHS} latest months")
    parser.add_argument("--months", help="comma-separated YYYY-MM; default all")
    parser.add_argument("--repeat", type=int, default=1, help="runs per month, to see the noise")
    parser.add_argument(
        "--no-aliases", action="store_true", help="send real institution names, to compare"
    )
    parser.add_argument("--dry-run", action="store_true", help="extractors: build the cases, call no model")
    args = parser.parse_args()
    if args.dry_run and args.agent not in extractor_eval.EXTRACTORS:
        parser.error("--dry-run is only for the extractor evals")
    if args.agent == "replay" and (args.models or args.screen or args.repeat != 1 or args.no_aliases):
        parser.error("replay runs the app as it is: only --months and --originals apply")

    trace_agents_only()
    if args.agent == "replay":
        models = list(AGENT_MODELS)
    elif args.models is None:
        defaults = {"classifier": CLASSIFIER_MODEL, "router": ROUTER_MODEL}
        defaults |= {name: e.model for name, e in extractor_eval.EXTRACTORS.items()}
        models = [defaults[args.agent]]
    elif args.models == "catalog":
        models = [c.name for c in catalog.CATALOG]
    else:
        models = [m.strip() for m in args.models.split(",") if m.strip()]
    catalog.check_approved(models)
    months = [_month(m.strip()) for m in args.months.split(",")] if args.months else None
    if args.agent != "classifier":
        if not args.originals:
            raise SystemExit(f"The {args.agent} eval needs --originals (or EVALS_ORIGINALS).")
        folder = Path(args.originals).expanduser()
        if args.agent == "replay":
            asyncio.run(run_replay(months, folder))
        elif args.agent == "router":
            asyncio.run(run_router(models, months, args.repeat, folder, screen=args.screen))
        else:
            asyncio.run(run_extractor(
                args.agent, models, months, args.repeat, folder, screen=args.screen, dry_run=args.dry_run
            ))
        return
    asyncio.run(
        run_classifier(models, months, args.repeat, aliases=not args.no_aliases, screen=args.screen)
    )


if __name__ == "__main__":
    main()
