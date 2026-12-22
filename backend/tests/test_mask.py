"""Tests for the masker (`app.services.mask`). The institutions here are made up."""

from dataclasses import dataclass

from pydantic import BaseModel

from app.services import mask

ALIASES = (
    ("Globex Brokerage", "Broker A"),
    ("GB", "Broker A"),
    ("Acme Bank", "Bank A"),
    ("Initech", "Employer A"),
)


# ── for_llm ───────────────────────────────────────────────────────────────────


def test_masks_case_insensitively_with_spaces_optional():
    assert mask.for_llm("ACME BANK transfer", ALIASES) == "Bank A transfer"
    assert mask.for_llm("from ACMEBANK and acme bank", ALIASES) == "from Bank A and Bank A"
    assert mask.for_llm("Checking – Acme Bank", ALIASES) == "Checking – Bank A"


def test_masks_whole_words_only():
    assert mask.for_llm("GB PROJECTGB GBX", ALIASES) == "Broker A PROJECTGB GBX"


def test_names_sharing_an_alias_restore_to_the_first_one():
    assert mask.for_llm("GB and Globex Brokerage", ALIASES) == "Broker A and Broker A"
    assert mask.restore("Broker A", ALIASES) == "Globex Brokerage"


def test_an_alias_is_never_masked_again():
    assert mask.for_llm("Bank", (("Bank", "Bank A"),)) == "Bank A"


def test_no_aliases_changes_nothing():
    assert mask.for_llm("Acme Bank", ()) == "Acme Bank"
    assert mask.restore("Bank A", ()) == "Bank A"


# ── restore ───────────────────────────────────────────────────────────────────


def test_restore_is_exact_case_and_whole_word():
    assert mask.restore("broker a, Broker Account, Bank AB", ALIASES) == (
        "broker a, Broker Account, Bank AB"
    )
    assert mask.restore("Employer contribution, Employer A match", ALIASES) == (
        "Employer contribution, Initech match"
    )


class Line(BaseModel):
    description: str
    amount: float


class Extracted(BaseModel):
    lines: list[Line]
    lender: str | None = None


@dataclass(frozen=True)
class Row:
    description: str
    code: int


def test_restore_walks_an_agents_output_and_returns_a_copy():
    out = Extracted(lines=[Line(description="Bank A ATM FEE", amount=-3.0)], lender="Broker A")
    back = mask.restore(out, ALIASES)
    assert back == Extracted(
        lines=[Line(description="Acme Bank ATM FEE", amount=-3.0)], lender="Globex Brokerage"
    )
    assert out.lines[0].description == "Bank A ATM FEE"  # the original is untouched


def test_restore_walks_dataclasses_dicts_and_tuples():
    value = {"rows": (Row("Pay to Employer A", 1),), "n": 2}
    assert mask.restore(value, ALIASES) == {"rows": (Row("Pay to Initech", 1),), "n": 2}


def test_masked_then_restored_is_the_main_name():
    text = "TRANSFER TO GLOBEX BROKERAGE FROM ACME BANK"
    assert mask.restore(mask.for_llm(text, ALIASES), ALIASES) == (
        "TRANSFER TO Globex Brokerage FROM Acme Bank"
    )


def feed(pieces: list[str]) -> list[str]:
    restorer = mask.StreamRestorer(ALIASES)
    return [*(restorer.feed(p) for p in pieces), restorer.flush()]


def test_a_stream_is_restored_however_it_is_split():
    text = "Bank A and Broker A, not Bank AB or xBank A. Employer A's **Bank A**"
    whole = mask.restore(text, ALIASES)
    assert "Acme Bank" in whole
    for size in range(1, len(text) + 1):
        pieces = [text[i : i + size] for i in range(0, len(text), size)]
        assert "".join(feed(pieces)) == whole


def test_a_stream_only_holds_back_what_could_be_an_alias():
    assert feed(["Hello ", "Ba", "sil. Bank A"]) == ["Hello ", "", "Basil. ", "Acme Bank"]


def test_a_stream_without_aliases_passes_through():
    restorer = mask.StreamRestorer(())
    assert restorer.feed("Bank A") == "Bank A" and restorer.flush() == ""
