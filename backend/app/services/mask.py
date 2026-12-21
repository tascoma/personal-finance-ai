"""Mask institution and employer names before text goes to an LLM, and restore them after.

The partner of `scrub.py`: the scrubber removes names and numbers for good; the masker
swaps a name for a stable alias (`Bank OZK` → `Bank A`) and swaps it back in what the
model returns. Stable, so the router can still match "Bank A" in a statement to
"Checking – Bank A" in the chart of accounts.

No DB, no network, no LLM. Callers load the aliases (`term_service.load_aliases`) and
pass them in. Every agent run masks its prompt (`for_llm`) and restores its output
(`restore`); a tool masks what it returns, where it scrubs it.
"""

import dataclasses
import re
from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from pydantic import BaseModel

# (name, alias) pairs, oldest first. Several names may share an alias; the first is the
# main name, the one the alias is restored to. A tuple, so the patterns can be cached.
Aliases = tuple[tuple[str, str], ...]

# A word and a capital letter: "Bank A", "Employer B". Never a plain word, which would
# be restored to the real name wherever a model happens to use it.
ALIAS_RE = re.compile(r"[A-Za-z]{3,} [A-Z]")


def for_llm(text: str, aliases: Aliases) -> str:
    """Swap each name for its alias. Case-insensitive, whole words, spaces optional."""
    if not aliases or not text:
        return text
    pattern, to_alias = _mask_patterns(aliases)
    return pattern.sub(lambda m: to_alias[_key(m.group())], text)


def restore(value: Any, aliases: Aliases) -> Any:
    """Swap each alias back for its main name, in a string or in an agent's output.

    Exact case and whole words, so "Employer contribution" is left alone. Walks models,
    dataclasses, lists and dicts, and returns a copy.
    """
    if not aliases:
        return value
    pattern, to_name = _restore_patterns(aliases)
    return _walk(value, lambda s: pattern.sub(lambda m: to_name[m.group()], s))


# ── patterns ────────────────────────────────────────────────────────────────


def _key(name: str) -> str:
    return re.sub(r"\s+", "", name).lower()


def _whole_words(patterns: Sequence[str], flags: int = 0) -> re.Pattern[str]:
    # One alternation, longest first, so a replacement is never matched again.
    return re.compile(r"(?<!\w)(?:" + "|".join(patterns) + r")(?!\w)", flags)


@lru_cache(maxsize=8)
def _mask_patterns(aliases: Aliases) -> tuple[re.Pattern[str], dict[str, str]]:
    names = sorted({name for name, _ in aliases}, key=len, reverse=True)
    # Spaces optional, as for private names: some PDFs extract "BANKOZK".
    pattern = _whole_words(
        [r"\s*".join(re.escape(t) for t in n.split()) for n in names], re.IGNORECASE
    )
    return pattern, {_key(name): alias for name, alias in aliases}


@lru_cache(maxsize=8)
def _restore_patterns(aliases: Aliases) -> tuple[re.Pattern[str], dict[str, str]]:
    to_name: dict[str, str] = {}
    for name, alias in aliases:
        to_name.setdefault(alias, name)
    pattern = _whole_words([re.escape(a) for a in sorted(to_name, key=len, reverse=True)])
    return pattern, to_name


def _walk(value: Any, f: Any) -> Any:
    if isinstance(value, str):
        return f(value)
    if isinstance(value, BaseModel):
        return value.model_copy(
            update={k: _walk(getattr(value, k), f) for k in type(value).model_fields}
        )
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.replace(
            value, **{fl.name: _walk(getattr(value, fl.name), f) for fl in dataclasses.fields(value) if fl.init}
        )
    if isinstance(value, list | tuple):
        return type(value)(_walk(v, f) for v in value)
    if isinstance(value, dict):
        return {k: _walk(v, f) for k, v in value.items()}
    return value
