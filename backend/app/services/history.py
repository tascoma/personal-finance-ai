"""How descriptions were posted in other periods: the classifier's memory.

Loaded once per classify run with one query, then read in memory. The classifier's batches run
concurrently and can't share the request's session, so its `past_classifications` tool reads this
instead of querying. Descriptions are scrubbed and masked here, so what the tool returns is safe to send.
"""

import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.period import Period
from app.models.raw_transaction import RawTransaction
from app.services import mask, scrub
from app.services.parse import normalize_description
from app.services.scrub import PrivateTerm

SEARCH_LIMIT = 10
# A description is split when no one account holds this share of its past postings. One stray
# posting (a single Chick-fil-A row on Groceries) doesn't make a merchant ambiguous.
SPLIT_SHARE = 0.9


@dataclass(frozen=True)
class PastClassification:
    description: str  # scrubbed, as it appeared on a statement
    account_code: int
    account_name: str
    times_posted: int
    last_posted: date


@dataclass(frozen=True)
class _Group:
    key: str  # normalized description, never sent to a model
    is_active: bool
    row: PastClassification


class History:
    def __init__(self, groups: Sequence[_Group] = ()) -> None:
        self._groups = sorted(groups, key=lambda g: g.row.last_posted, reverse=True)
        accounts: dict[str, set[int]] = defaultdict(set)
        posted: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
        for g in self._groups:
            accounts[g.key].add(g.row.account_code)
            posted[g.key][g.row.account_code] += g.row.times_posted
        # A description always posted to one account that is still active.
        self._single = {
            g.key: g.row.account_code
            for g in self._groups
            if g.is_active and len(accounts[g.key]) == 1
        }
        # A description posted across several accounts, like one store that sells groceries,
        # fuel and household goods. No model can tell which from the text, so a person decides.
        self._split = {
            key
            for key, counts in posted.items()
            if max(counts.values()) < SPLIT_SHARE * sum(counts.values())
        }

    def single_account(self, description: str) -> int | None:
        """The account a description was always posted to, or None if never or to several."""
        return self._single.get(normalize_description(description))

    def is_split(self, description: str) -> bool:
        """Whether a description's past postings are spread over accounts, none with 90%."""
        return normalize_description(description) in self._split

    def search(self, merchant: str, limit: int = SEARCH_LIMIT) -> list[PastClassification]:
        """Active-account postings whose description contains `merchant`, newest first."""
        needle = normalize_description(merchant)
        if not needle:
            return []
        return [g.row for g in self._groups if g.is_active and needle in g.key][:limit]


async def load(
    db: AsyncSession,
    period_id: uuid.UUID,
    keep_terms: Sequence[str] = (),
    redact_terms: Sequence[PrivateTerm] = (),
    before: date | None = None,
    aliases: mask.Aliases = (),
) -> History:
    """Posted rows from every other period, one group per description and account.

    `before` keeps only periods that start before that date. The evals replay a month with it,
    so the classifier sees only the history that existed then.
    """
    # The SQL twin of `parse.normalize_description`: collapse whitespace, trim, lowercase.
    normalized = func.lower(
        func.trim(func.regexp_replace(RawTransaction.description, r"\s+", " ", "g"))
    )
    query = (
        select(
            normalized,
            func.min(RawTransaction.description),
            Account.account_code,
            Account.account_name,
            Account.is_active,
            func.count(),
            func.max(RawTransaction.txn_date),
        )
        .join(Account, Account.account_code == RawTransaction.suggested_account_code)
        .where(RawTransaction.status == "posted", RawTransaction.period_id != period_id)
        .group_by(normalized, Account.account_code, Account.account_name, Account.is_active)
    )
    if before is not None:
        query = query.join(Period, Period.period_id == RawTransaction.period_id).where(
            Period.period_start < before
        )
    rows = await db.execute(query)
    return History([
        _Group(
            key=key,
            is_active=is_active,
            row=PastClassification(
                description=mask.for_llm(
                    scrub.for_llm(
                        description, "description", keep_terms=keep_terms, redact_terms=redact_terms
                    )[0],
                    aliases,
                ),
                account_code=code,
                account_name=mask.for_llm(name, aliases),
                times_posted=count,
                last_posted=last,
            ),
        )
        for key, description, code, name, is_active, count, last in rows.all()
    ])
