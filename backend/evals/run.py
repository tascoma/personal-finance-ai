"""Run an agent eval against the local database, through the gateway.

Usage (from backend/):
    uv run python -m evals.run classifier
    uv run python -m evals.run classifier --models gateway/anthropic:claude-haiku-5-5 --months 2026-10,2026-11

Runs cost money and send scrubbed statement text to each model's provider, so they're by hand,
never in CI. Prints a table per model and a pooled summary, and writes each model's misses
(scrubbed descriptions only) to evals/out/, which is gitignored.
"""

import argparse
import asyncio
import json
from datetime import date, datetime
from functools import partial
from pathlib import Path

from pydantic_evals import Dataset

from app.agents.models import AGENT_MODEL, MODEL_CONCURRENCY
from app.core.config import get_settings
from app.core.tracing import setup_tracing
from app.databases.session import SessionLocal, engine
from evals.build import classifier_cases
from evals.classifier import ClassifierRun, ClassifierScore, Counts, classify_month, misses, score

OUT_DIR = Path(__file__).parent / "out"


def _month(value: str) -> date:
    return datetime.strptime(value, "%Y-%m").date()


async def run_classifier(
    models: list[str], months: list[date] | None, repeat: int, aliases: bool = True
) -> None:
    async with SessionLocal() as db:
        cases, inactive = await classifier_cases(db, months)
    await engine.dispose()
    if not cases:
        raise SystemExit("No posted statement rows in the database for those months.")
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

        total, cost, seconds, failed, wrong = Counts(), 0.0, 0.0, 0, []
        for case in report.cases:
            run: ClassifierRun = case.output
            total += score(case.inputs, run, case.metadata)
            cost = cost + float(run.cost) if run.cost is not None and cost is not None else None
            seconds += run.seconds
            failed += run.failed_batches
            wrong += misses(case.inputs, run, case.metadata)
        for case in report.failures:
            print(f"  {case.name} failed: {case.error_message}")
            failed += 1
        name = model.removeprefix("gateway/").replace(":", "_").replace("/", "_")
        name += "" if aliases else "-no-aliases"
        (OUT_DIR / f"{stamp}-classifier-{name}.json").write_text(json.dumps(wrong, indent=1))
        summary.append((model, total, cost, seconds, failed))

    print(f"\nPooled over {len(cases)} months x {repeat} (misses in {OUT_DIR}/{stamp}-*):")
    print(f"{'model':45} {'rows':>5} {'all':>6} {'model':>6} {'hist':>6} {'conf':>6} "
          f"{'flag':>6} {'miss':>5} {'cost $':>7} {'secs':>6} {'fail':>4}")
    for model, c, cost, seconds, failed in summary:
        r = c.rates()
        cost_text = f"{cost:7.3f}" if cost is not None else "      ?"
        print(f"{model:45} {c.rows:5} {r['accuracy']:6.1%} {r['model_accuracy']:6.1%} "
              f"{r['history_accuracy']:6.1%} {r['confident_accuracy']:6.1%} {r['flagged']:6.1%} "
              f"{c.missing:5} {cost_text} {seconds:6.0f} {failed:4}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("agent", choices=["classifier"])
    parser.add_argument("--models", default=AGENT_MODEL, help="comma-separated gateway model names")
    parser.add_argument("--months", help="comma-separated YYYY-MM; default all")
    parser.add_argument("--repeat", type=int, default=1, help="runs per month, to see the noise")
    parser.add_argument(
        "--no-aliases", action="store_true", help="send real institution names, to compare"
    )
    args = parser.parse_args()

    setup_tracing(get_settings())
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    months = [_month(m.strip()) for m in args.months.split(",")] if args.months else None
    asyncio.run(run_classifier(models, months, args.repeat, aliases=not args.no_aliases))


if __name__ == "__main__":
    main()
