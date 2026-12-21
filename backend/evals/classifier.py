"""The classifier eval: the task that runs a replayed month, and how it is scored."""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from decimal import Decimal

from pydantic_ai.messages import ModelResponse
from pydantic_evals.evaluators import Evaluator, EvaluatorContext

from app.agents.classifier import classifier_agent
from app.agents.deps import ClassifierDeps
from app.agents.models import get_model
from app.services import mask
from app.services.classify import CONFIDENCE_FLAG_THRESHOLD, classifier_prompt
from evals.build import AnswerKey, ClassifierInputs

logger = logging.getLogger(__name__)

BATCH_SIZE = 25  # as in classify_period


@dataclass
class Suggestion:
    account_code: int
    confidence: float


@dataclass
class ClassifierRun:
    suggestions: dict[str, Suggestion] = field(default_factory=dict)
    failed_batches: int = 0
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: Decimal | None = Decimal(0)  # None when a response had no known price
    seconds: float = 0.0


async def classify_month(
    inputs: ClassifierInputs, model_name: str, limit: asyncio.Semaphore
) -> ClassifierRun:
    """Run the month's rows through the classifier in production's batches. A failed batch is
    counted, not raised, so one bad response doesn't end a sweep."""
    run = ClassifierRun()
    deps = ClassifierDeps(history=inputs.history, aliases=inputs.aliases)
    model = get_model(model_name)
    started = time.perf_counter()

    async def one(batch) -> None:
        prompt = mask.for_llm(
            classifier_prompt(inputs.coa_table, batch, inputs.keep_terms, inputs.redact_terms),
            inputs.aliases,
        )
        async with limit:
            try:
                result = await classifier_agent.run(prompt, model=model, deps=deps)
            except Exception:
                logger.exception("batch failed (%s, %s)", inputs.period_start, model_name)
                run.failed_batches += 1
                return
        for s in result.output.suggestions:
            run.suggestions[s.id] = Suggestion(s.account_code, s.confidence)
        usage = result.usage
        run.requests += usage.requests
        run.input_tokens += usage.input_tokens
        run.output_tokens += usage.output_tokens
        for message in result.new_messages():
            if isinstance(message, ModelResponse):
                run.cost = _add_cost(run.cost, message)

    rows = inputs.rows
    await asyncio.gather(*(one(rows[i : i + BATCH_SIZE]) for i in range(0, len(rows), BATCH_SIZE)))
    run.seconds = time.perf_counter() - started
    return run


def _add_cost(total: Decimal | None, response: ModelResponse) -> Decimal | None:
    if total is None:
        return None
    try:
        return total + response.cost().total_price
    except LookupError:  # genai-prices doesn't know the model
        return None


@dataclass
class Counts:
    """Row counts for one month or many. Add them up, then read the rates."""

    rows: int = 0
    correct: int = 0
    model_rows: int = 0
    model_correct: int = 0
    history_rows: int = 0
    history_correct: int = 0
    confident: int = 0  # model rows at or above the flag threshold, and not split in history
    confident_correct: int = 0
    missing: int = 0  # model rows with no suggestion, or an account not in the chart

    def __add__(self, other: "Counts") -> "Counts":
        return Counts(**{k: getattr(self, k) + getattr(other, k) for k in vars(self)})

    def rates(self) -> dict[str, float]:
        def rate(n: int, d: int) -> float:
            return n / d if d else 0.0

        return {
            "accuracy": rate(self.correct, self.rows),
            "model_accuracy": rate(self.model_correct, self.model_rows),
            "history_accuracy": rate(self.history_correct, self.history_rows),
            "confident_accuracy": rate(self.confident_correct, self.confident),
            "flagged": rate(self.model_rows - self.confident, self.model_rows),
        }


def score(inputs: ClassifierInputs, run: ClassifierRun, key: AnswerKey) -> Counts:
    valid = inputs.valid_codes
    c = Counts()
    for txn_id, code in inputs.matched.items():
        right = code == key.expected[txn_id]
        c.rows += 1
        c.correct += right
        c.history_rows += 1
        c.history_correct += right
    for row in inputs.rows:
        s = run.suggestions.get(row.id)
        c.rows += 1
        c.model_rows += 1
        if s is None or s.account_code not in valid:
            c.missing += 1  # flagged in production, so it isn't counted as confident
            continue
        right = s.account_code == key.expected[row.id]
        c.correct += right
        c.model_correct += right
        split = inputs.history.is_split(row.description)  # always flagged in production
        if not split and Decimal(str(s.confidence)) >= CONFIDENCE_FLAG_THRESHOLD:
            c.confident += 1
            c.confident_correct += right
    return c


def misses(inputs: ClassifierInputs, run: ClassifierRun, key: AnswerKey) -> list[dict]:
    """Rows the classifier got wrong, with scrubbed descriptions, for finding patterns later."""
    out = []
    for txn_id, code in inputs.matched.items():
        if code != key.expected[txn_id]:
            out.append(_miss(inputs, txn_id, code, None, "history", key))
    for row in inputs.rows:
        s = run.suggestions.get(row.id)
        if s is None or s.account_code != key.expected[row.id]:
            out.append(
                _miss(inputs, row.id, s and s.account_code, s and s.confidence, "model", key)
            )
    return out


def _miss(inputs, txn_id, got, confidence, by, key) -> dict:
    return {
        "month": inputs.period_start.strftime("%Y-%m"),
        "description": inputs.descriptions[txn_id],
        "expected": key.expected[txn_id],
        "got": got,
        "confidence": confidence,
        "by": by,
    }


@dataclass
class ClassifierScore(Evaluator[ClassifierInputs, ClassifierRun, AnswerKey]):
    """One month's rates. Tokens and cost show up as the report's metrics, read from the traces."""

    def evaluate(self, ctx: EvaluatorContext[ClassifierInputs, ClassifierRun, AnswerKey]):
        assert ctx.metadata is not None
        run = ctx.output
        result: dict[str, float | int] = score(ctx.inputs, run, ctx.metadata).rates()
        result["failed_batches"] = run.failed_batches
        return result
