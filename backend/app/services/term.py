"""Private terms: names and numbers redacted from every prompt.

`scrub.py` has no database, so callers load the terms here and pass them in as
`redact_terms`.
"""

import logging
import re
import uuid
from collections.abc import Iterable, Sequence

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.term import Term
from app.services.scrub import PrivateTerm, is_card_number

logger = logging.getLogger(__name__)

MIN_NAME_LENGTH = 3
# Fewer digits is a last-4 (not secret) or too likely to be a year or an amount.
MIN_NUMBER_DIGITS = 6


class TermRejected(ValueError):
    """The value can't be stored as a private term; the message says why."""


class TermExists(ValueError):
    pass


async def load(db: AsyncSession) -> list[PrivateTerm]:
    rows = (await db.scalars(select(Term))).all()
    return [PrivateTerm(t.term, t.kind) for t in rows]


async def list_terms(db: AsyncSession) -> list[Term]:
    return list((await db.scalars(select(Term).order_by(Term.created_at))).all())


def _parse(raw: str) -> PrivateTerm:
    """Decide the kind and normalize: numbers to digits, names to single spaces."""
    value = " ".join(raw.split())
    if re.fullmatch(r"[\d \-]+", value):
        digits = re.sub(r"\D", "", value)
        if is_card_number(digits):
            raise TermRejected(
                "That's a card number. Card numbers are already caught on every document, "
                "and storing one would keep cardholder data in the database."
            )
        if len(digits) < MIN_NUMBER_DIGITS:
            raise TermRejected(f"A number needs at least {MIN_NUMBER_DIGITS} digits.")
        return PrivateTerm(digits, "number")
    if len(value) < MIN_NAME_LENGTH:
        raise TermRejected(f"A name needs at least {MIN_NAME_LENGTH} characters.")
    return PrivateTerm(value, "name")


async def add(db: AsyncSession, raw: str) -> Term:
    parsed = _parse(raw)
    exists = await db.scalar(
        select(Term.id).where(func.lower(Term.term) == parsed.value.lower())
    )
    if exists:
        raise TermExists("That term is already on the list.")
    term = Term(term=parsed.value, kind=parsed.kind, source="user")
    db.add(term)
    await db.flush()
    await db.refresh(term)
    return term


async def delete(db: AsyncSession, term_id: uuid.UUID) -> bool:
    term = await db.get(Term, term_id)
    if term is None:
        return False
    await db.delete(term)
    await db.flush()
    return True


async def learn(
    db: AsyncSession, detected: Iterable[PrivateTerm], keep_terms: Sequence[str]
) -> list[PrivateTerm]:
    """Save values the scrubber's rules were sure of, so they're caught everywhere.

    A value that equals or contains an account name is skipped: it would redact
    the name the router matches on. Adds to the caller's transaction; the caller
    commits. Logs a count only. Returns the values it kept, so a run already
    holding the terms in memory can redact them from its next document.
    """
    keep = [k.lower() for k in keep_terms if k]
    new = [
        t
        for t in detected
        if not any(k in t.value.lower() or t.value.lower() in k for k in keep)
        and not (t.kind == "number" and is_card_number(t.value))
        and len(t.value) >= (MIN_NUMBER_DIGITS if t.kind == "number" else MIN_NAME_LENGTH)
    ]
    if not new:
        return []
    result = await db.execute(
        insert(Term)
        .values([{"term": t.value, "kind": t.kind, "source": "detected"} for t in new])
        .on_conflict_do_nothing(index_elements=["term"])
    )
    if result.rowcount:
        logger.info("Learned %d private terms from a document", result.rowcount)
    return new
