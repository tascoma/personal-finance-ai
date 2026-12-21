"""Private terms: names and numbers redacted from every prompt, and aliases.

`scrub.py` has no database, so callers load the terms here and pass them in as
`redact_terms`. Aliases (`kind='alias'`) aren't redacted: callers load them with
`load_aliases` and pass them to `mask`, which swaps them in and back.
"""

import logging
import re
import uuid
from collections.abc import Iterable, Sequence

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.term import Term
from app.services.mask import ALIAS_RE, Aliases
from app.services.scrub import PrivateTerm, is_card_number

logger = logging.getLogger(__name__)

MIN_NAME_LENGTH = 3
# "EJ" is a real institution short name. Aliases match whole words, so two letters are safe.
MIN_ALIAS_NAME_LENGTH = 2
# Fewer digits is a last-4 (not secret) or too likely to be a year or an amount.
MIN_NUMBER_DIGITS = 6


class TermRejected(ValueError):
    """The value can't be stored as a private term; the message says why."""


class TermExists(ValueError):
    pass


async def load(db: AsyncSession) -> list[PrivateTerm]:
    rows = (await db.scalars(select(Term).where(Term.kind != "alias"))).all()
    return [PrivateTerm(t.term, t.kind) for t in rows]


async def load_aliases(db: AsyncSession) -> Aliases:
    """(name, alias) pairs, oldest first: the first name added for an alias is its main name."""
    rows = (
        await db.scalars(select(Term).where(Term.kind == "alias").order_by(Term.created_at))
    ).all()
    return tuple((t.term, t.alias) for t in rows if t.alias)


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


async def _check_new(db: AsyncSession, value: str) -> None:
    exists = await db.scalar(select(Term.id).where(func.lower(Term.term) == value.lower()))
    if exists:
        raise TermExists("That term is already on the list.")


async def add(db: AsyncSession, raw: str) -> Term:
    parsed = _parse(raw)
    await _check_new(db, parsed.value)
    term = Term(term=parsed.value, kind=parsed.kind, source="user")
    db.add(term)
    await db.flush()
    await db.refresh(term)
    return term


async def add_alias(db: AsyncSession, raw_name: str, raw_alias: str) -> Term:
    """Add a name the models see as `alias`. Several names may share one alias."""
    name = " ".join(raw_name.split())
    alias = " ".join(raw_alias.split())
    if len(name) < MIN_ALIAS_NAME_LENGTH:
        raise TermRejected(f"A name needs at least {MIN_ALIAS_NAME_LENGTH} characters.")
    if not re.search(r"[A-Za-z]", name):
        raise TermRejected("A name needs letters. Numbers go on the private list.")
    if not ALIAS_RE.fullmatch(alias):
        raise TermRejected(
            'An alias is a word and a capital letter, like "Bank A" or "Employer B". '
            "A plain word would be mistaken for the real name wherever a model uses it."
        )
    if alias.lower() == name.lower():
        raise TermRejected("The alias has to differ from the name.")
    await _check_new(db, name)
    taken = await db.scalar(
        select(Term.id).where(Term.kind == "alias", func.lower(Term.term) == alias.lower())
    )
    if taken:
        raise TermRejected("That alias is already a name on the list.")
    term = Term(term=name, kind="alias", alias=alias, source="user")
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
