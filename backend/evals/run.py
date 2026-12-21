"""Run an agent eval against the local database, through the gateway.

Usage (from backend/):
    uv run python -m evals.run classifier
    uv run python -m evals.run classifier --models gateway/anthropic:claude-haiku-5-5 --months 2026-10,2026-11
    uv run python -m evals.run classifier --models catalog --screen      # screen every candidate
    uv run python -m evals.run classifier --models a,b,c --repeat 3      # confirm the top ones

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
import re
import statistics
from datetime import date, datetime
from functools import partial
from pathlib import Path

from pydantic_evals import Dataset

from app.agents.models import CLASSIFIER_MODEL, MODEL_CONCURRENCY
from app.core.config import get_settings
from app.core.tracing import setup_tracing
from app.databases.session import SessionLocal, engine
from evals import models as catalog
from evals.build import classifier_cases
from evals.classifier import ClassifierRun, ClassifierScore, Counts, classify_month, misses, score

OUT_DIR = Path(__file__).parent / "out"


def _month(value: str) -> date:
    return datetime.strptime(value, "%Y-%m").date()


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


def _spread(scores: list[float]) -> float:
    """One run's noise: the standard deviation across passes, 0 with one pass."""
    return statistics.stdev(scores) if len(scores) > 1 else 0.0


def pick(summary: list) -> str:
    """The cheapest model whose model-row accuracy is within the runs' noise of the best.

    The bar is the best mean minus the larger of the two models' spreads (one standard
    deviation of their pass scores). A model with failed batches never meets it.
    """
    rows = [(m, statistics.mean(p), _spread(p), cost, failed) for m, _, cost, _, failed, p in summary]
    best_model, best, best_spread, *_ = max(rows, key=lambda r: r[1])
    meets = [
        r for r in rows
        if r[4] == 0 and r[3] is not None and r[1] >= best - max(best_spread, r[2])
    ]
    lines = [f"\nBest: {best_model} at {best:.1%} on model rows (± {best_spread:.1%})."]
    if not meets:
        return "\n".join([*lines, "No priced model without failures meets the bar."])
    cheapest = min(meets, key=lambda r: r[3])
    lines.append("Meets the bar: " + ", ".join(f"{r[0]} ({r[1]:.1%}, ${r[3]:.4f}/month)" for r in meets))
    lines.append(f"Pick: {cheapest[0]}, the cheapest of those.")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("agent", choices=["classifier"])
    parser.add_argument(
        "--models", default=CLASSIFIER_MODEL, help="comma-separated gateway model names, or 'catalog'"
    )
    parser.add_argument("--screen", action="store_true", help=f"only the {SCREEN_MONTHS} latest months")
    parser.add_argument("--months", help="comma-separated YYYY-MM; default all")
    parser.add_argument("--repeat", type=int, default=1, help="runs per month, to see the noise")
    parser.add_argument(
        "--no-aliases", action="store_true", help="send real institution names, to compare"
    )
    args = parser.parse_args()

    setup_tracing(get_settings())
    if args.models == "catalog":
        models = [c.name for c in catalog.CATALOG]
    else:
        models = [m.strip() for m in args.models.split(",") if m.strip()]
    catalog.check_approved(models)
    months = [_month(m.strip()) for m in args.months.split(",")] if args.months else None
    asyncio.run(
        run_classifier(models, months, args.repeat, aliases=not args.no_aliases, screen=args.screen)
    )


if __name__ == "__main__":
    main()
