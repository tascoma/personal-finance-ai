"""Deterministic PII/PCI redaction applied at the LLM boundary.

Statement text is scrubbed on its way out to Anthropic, not on its way into the
database: `raw_transactions.description` and the journal stay verbatim so the
dedup hash in `app.services.parse` and the audit trail still match the source
document. Nothing here is probabilistic — no NER, no model, no confidence
scores. Same input, same output, every time.

No DB, no network, no LLM. Callers pass `keep_terms` (the user's
chart-of-accounts names) because two signals have to survive the scrub or the
pipeline breaks:

  - The institution / product name. `app.agents.router` matches a
    statement to its source account on that name.
  - The last 4 digits of an account number, which the same prompt uses as its
    fallback match. Every replacement below therefore keeps the last 4 digits.

Amounts, dates, and payroll labels are never touched: the paystub extractor
matches labels against `Account.paystub_mapping`, and the amounts are the whole
point of the extraction.
"""

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Literal

logger = logging.getLogger(__name__)

Kind = Literal["document", "description"]

MASK = "••"  # "••" — precedes a preserved last-4

# Sentinel used to park `keep_terms` while the rules run. NUL cannot appear in
# pdfplumber output or a CSV cell, so it can never collide with real content.
_SENTINEL = "\x00K{}\x00"
_SENTINEL_RE = re.compile(r"\x00K(\d+)\x00")

US_STATES = (
    "AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO"
    "|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC"
)

STREET_SUFFIXES = (
    "ST|STREET|AVE|AVENUE|RD|ROAD|BLVD|BOULEVARD|DR|DRIVE|LN|LANE|CT|COURT|WAY"
    "|PL|PLACE|TER|TERRACE|CIR|CIRCLE|HWY|HIGHWAY|PKWY|PARKWAY|TRL|TRAIL|SQ|SQUARE"
)

# Labels that introduce an identifier. `emp`/`employee` catches the 9-digit
# employee number printed beside the mailing address on every paystub.
ID_LABELS = "account|acct|card|member|loan|policy|routing|emp|employee"

# Columns whose values are identifiers, matched by header name. In a spreadsheet the
# header already says what the column is, so `redact_columns` masks it structurally
# rather than hoping a digit-run rule catches it: the generic rule needs 9+ digits,
# so a 7- or 8-digit account number would otherwise pass through in full.
SENSITIVE_COLUMN_ALIASES = (
    "account number", "account no", "account num", "account", "acct", "acct no",
    "card number", "card no", "card", "member number", "member id", "member no",
    "routing", "routing number", "aba",
    "check", "check number", "check no", "chkref", "chk ref", "ref", "reference",
    "ssn", "tax id", "tin", "customer id", "customer number",
)


# ── patterns ────────────────────────────────────────────────────────────────


_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")

# 13-19 digits, or four groups of 4 separated consistently by a space or a dash.
# Each alternative is greedy from the leftmost position, so a dashed PAN is always
# consumed whole and a leading dash ("Card No-4111...") can't hide one.
_PAN_RE = re.compile(
    r"(?<![\d.,])(?:\d{13,19}|\d{4}(?:-\d{4}){3}|\d{4}(?: \d{4}){3})(?![\d.,])"
)

# No trailing \b on the label: pdfplumber collapses "Account Number" into the
# single token "AccountNumber" on real statements, and the qualifier group has to
# be free to pick up the glued-on "Number".
_LABELLED_ID_RE = re.compile(
    rf"\b({ID_LABELS})"                                      # 1: the label
    r"(\s*(?:nos?\.?|numbers?|#|ids?|ending(?:\s+in)?))?"     # 2: optional qualifier
    # `=` is in the class because tabular peeks render as "Account Number=2122902212";
    # without it the label sits right beside the value and buys nothing.
    r"(\s*[:#=-]?\s*)"                                       # 3: separator
    r"([Xx*•\d](?:[Xx*•\d-]|\ (?=[Xx*•\d])){3,})"   # 4: the value
    # A letter straight after the digits means this is not an identifier: in a
    # space-collapsed PDF, "LoanNumber:6203S37THST" is the property address, and
    # masking "6203" would mangle it into "[ACCT ••6203]S37THST". Trailing digits
    # are rejected too — otherwise the value group just backtracks off its last
    # digit to satisfy the guard, which both matches anyway and reports a last-4
    # that is shifted by one.
    r"(?![\dA-Za-z])",
    re.IGNORECASE,
)

# Bare digit runs of 9+, dashes allowed — mail-routing barcodes, ACH trace refs,
# ZIP+4. The lookarounds keep it off money: a run may not start after `$`, a
# digit, or a digit-then-separator, and may not be followed by a digit or by a
# separator-then-digit. A plain trailing comma is fine — the digest peek renders
# as "Description=REF 8829384719283, ChkRef=".
_LONG_NUMBER_RE = re.compile(r"(?<![\d$])(?<![\d][.,])\d[\d-]{7,}\d(?![\d])(?![.,]\d)")

# A short letter prefix glued to 7+ digits: how brokers write account numbers ("Z12345678").
# The digits alone are too few for the rule above. Six digits is a terminal or store number
# ("AR000092"), which the classifier needs, and a date in a filename ("OZK20261130") is kept.
_PREFIXED_ID_RE = re.compile(
    r"(?<![\w$])[A-Za-z]{1,3}-?(?!20\d\d(?:0[1-9]|1[0-2])[0-3]\d(?!\d))\d{7,}(?!\w)(?![.,]\d)"
)

# Dates _LONG_NUMBER_RE would otherwise swallow, e.g. 04-30-2026.
_DATE_LIKE_RE = re.compile(r"^(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}-\d{1,2}-\d{2,4})$")

# Peer-to-peer rails put a counterparty's real name in the memo — "VENMO Zach John
# New York NY CNP TX 327676". No pattern rule finds a bare name, but the rail token
# in front of it is a reliable anchor, so the name is redacted by position instead.
P2P_RAILS = (
    "WESTERN UNION|SQUARE CASH|APPLE CASH|CASH ?APP|MONEYGRAM|POPMONEY"
    "|VENMO|ZELLE|PAYPAL"
)

# Rail protocol words that sit between the rail and the name. Skipped rather than
# treated as the name, so "ZELLE PAYMENT FROM John Smith" still redacts the person.
_P2P_SKIP = (
    "PAYMENTS?|TRANSFERS?|FROM|TO|SENT|RECEIVED|CASH ?OUT|CASHOUT"
    "|XFER|DEBIT|CREDIT|INST|PMT|DES|ID|REF"
)

# A name-shaped word needs a lowercase letter straight after the capital, which is
# what separates "Zach"/"John" from the all-caps trailing refs ("NY", "CNP", "TX")
# and from tokens that open with a digit ("1INFINITELOOP"). That guard is also what
# terminates the run — matching stops at the first token that isn't name-shaped.
_NAME_WORD = r"[A-Z][a-z][A-Za-z'\-]*"

# The rail and the skip words are case-insensitive; the name group must NOT be, or
# the lowercase-letter guard stops discriminating. Hence the scoped `(?i:...)`
# groups rather than a flag on the whole pattern.
_P2P_COUNTERPARTY_RE = re.compile(
    rf"\b(?i:{P2P_RAILS})\b"
    rf"(?:[ \t]+(?i:{_P2P_SKIP})\b)*"
    rf"(?P<name>(?:[ \t]+{_NAME_WORD}){{1,4}})"
)

# The same names in capitals ("Zelle JOHN SMITH 555-..."). Case can't tell a name from a
# reference here, so this covers only the rails that pay people (PayPal is mostly shops), and
# leaves out the words those rails and banks print. Too much hidden is better than a name.
_NOT_A_NAME = (
    rf"(?:{_P2P_SKIP}|CNP|CONF|CONFIRMATION|RECURRING|SCHEDULED|ACCT|ACCOUNT|BANK|WEB|PPD|ACH"
    r"|VISA|CARD|INC|LLC)"
)
_P2P_CAPS_COUNTERPARTY_RE = re.compile(
    r"\b(?i:SQUARE CASH|APPLE CASH|CASH ?APP|POPMONEY|VENMO|ZELLE)\b"
    rf"(?:[ \t]+(?i:{_P2P_SKIP})\b)*"
    rf"(?P<name>(?:[ \t]+(?!{_NOT_A_NAME}\b)[A-Z][A-Z'\-]*\.?(?![\w#])){{1,4}})"
)

_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]{2,}\b")

# A real separator is required between all three groups, so this can't eat a
# bare 10-digit run (that is _LONG_NUMBER_RE's job) or a dollar amount.
# Separators are intra-line only: `\s` would let a match span a line break and
# silently weld two unrelated lines together.
_PHONE_RE = re.compile(
    r"(?<![\d-])(?:\+?1[-.  \t])?(?:\(\d{3}\)[ \t]?|\d{3}[-.  \t])\d{3}[-.  \t]\d{4}(?![\d-])"
)

# Every separator is optional. Some servicers' PDFs extract with no spaces at
# all — "ROGERSAR72758", "Dallas,TX75379-9063" — and a mandatory space between
# the state and the ZIP made this rule miss the address entirely.
_CITY_STATE_ZIP_RE = re.compile(
    rf"\b[A-Z][A-Za-z.\-']*(?:[ ][A-Z][A-Za-z.\-']*){{0,3}}[ \t]*,?[ \t]*"
    rf"(?:{US_STATES})[ \t]*\d{{5}}(?:-\d{{4}})?\b"
)

# The leading lookbehind stops the house number being read out of a date: on a
# real paystub the mailing address follows the deposit date on the same line, so
# "Deposit Date: 05/21/2026 123 MAIN ST" would otherwise match from "2026" and
# take the year with it.
# The unit designator, shared by both street patterns. The second alternative
# covers the bare "<letters>#<digits>" form real statements use — "C#211" — which
# carries no APT/STE keyword to key off.
_UNIT = (
    r"(?:[ \t]*(?:(?:APT|APARTMENT|STE|SUITE|UNIT|RM|ROOM|BLDG|LOT)\.?[ \t]*#?[ \t]*[\w-]+"
    r"|[A-Z]{0,3}#[ \t]*\d+[A-Z]?))?"
)

# Two street patterns rather than one with optional separators. A single pattern
# that allows zero-width separators lets the suffix attach to the tail of an
# ordinary word — "Total 100 Interest" matches as <100> <Intere> <st> — which
# would redact financial text. So: spaced addresses require whole-token
# separators and a whole-token suffix, and glued addresses (some servicers'
# PDFs extract with no spaces at all: "6203S37THST") are matched separately and
# case-sensitively, where an uppercase run before the suffix is the signal.
_STREET_SPACED_RE = re.compile(
    rf"(?<![/.\-])\b\d{{1,6}}[ \t]+(?:[A-Za-z0-9][\w.\-']*[ \t]+){{0,4}}"
    rf"\b(?:{STREET_SUFFIXES})\b\.?{_UNIT}",
    re.IGNORECASE,
)

_STREET_GLUED_RE = re.compile(
    rf"(?<![/.\-])\b\d{{1,6}}[A-Z][A-Z0-9.\-']*(?:{STREET_SUFFIXES})\b{_UNIT}"
)

# A mailing address can survive as fragments around a leftover unit number —
# "[ADDRESS] C#211 [CITY, ST ZIP]" still leaks it. Whatever short thing sits
# between a street match and a city/state/ZIP match belongs to that address, in
# whatever form ("C#211", "Apt 4B", "Bldg 2", "Fl 3"), so collapse the gap. Bound
# it by length and reject `$` so a stray money column can never be swallowed.
_ADDRESS_GAP_RE = re.compile(r"\[ADDRESS\][ \t]*[^\n$]{1,20}?[ \t]*\[CITY, ST ZIP\]")

_PO_BOX_RE = re.compile(r"\bP\.?[ \t]?O\.?[ \t]?BOX[ \t]*#?[ \t]*\d+", re.IGNORECASE)

_URL_RE = re.compile(r"\b(?:https?://|www\.)\S+", re.IGNORECASE)

# ── names ───────────────────────────────────────────────────────────────────
# A name has no structure of its own, so it is found by position: after a label
# that introduces a person, or on the line directly above a mailing address.

# An all-caps word or initial ("MICHAEL", "A", "JR."). The lookahead stops it at a
# Title-case word, which is how "JANE Q DOE Deposit Date:" ends at "DOE".
_CAPS_TOKEN = r"[A-Z][A-Z'\-]*\.?(?![a-z])"
# Words inside a name are one space apart; a wider gap is the next column.
_CAPS_NAME = rf"[A-Z][A-Z'\-]+(?![a-z])\.?(?:[ \t]{_CAPS_TOKEN}){{1,4}}"
_TITLE_NAME = (
    rf"{_NAME_WORD}(?:[ \t](?:{_NAME_WORD}|[A-Z]\.?(?![A-Za-z])|(?:Jr|Sr|II|III|IV)\.?)){{1,4}}"
)
# Some PDFs extract an address block with the spaces stripped: "JANEQDOE".
_GLUED_NAME = r"[A-Z]{6,}"

# Words that make a line above an address a business, not a person.
_BUSINESS_WORDS = frozenset(
    "INC LLC LLP LP LTD CORP CO COMPANY BANK MORTGAGE SERVICING SERVICES CREDIT UNION "
    "FINANCIAL ASSOCIATES TRUST NA".split()
)

# The next column's label: "Deposit Date:", "Emp #:".
_NEXT_LABEL = r"[ \t]+[A-Z][A-Za-z]*(?:[ \t]+[A-Z][A-Za-z]*)*[ \t]*#?:"

# A line that is nothing but a name.
_NAME_LINE_RE = re.compile(rf"[ \t]*(?:{_CAPS_NAME}|{_TITLE_NAME}|{_GLUED_NAME})[ \t]*")
# A name at the start of a line, followed by the next column's label
# ("JANE Q DOE JR. Deposit Date: 11/19/2026").
_NAME_BEFORE_LABEL_RE = re.compile(
    rf"^([ \t]*)({_CAPS_NAME}|{_TITLE_NAME})(?={_NEXT_LABEL})"
)

# Labels that introduce a person, then the name on the same line. A colon is
# required (except for "pay to the order of"), or "Name Changes" would match.
_NAME_LABELS = (
    r"(?:Employee[ \t]+)?Name|Account[ \t]?Holder|(?:Co-)?Borrowers?|Card[ \t]?holder"
)
_LABELLED_NAME_RE = re.compile(
    rf"\b((?i:{_NAME_LABELS})[ \t]*:|(?i:pay[ \t]+to[ \t]+the[ \t]+order[ \t]+of)[ \t]*:?)"
    rf"[ \t]*({_CAPS_NAME}|{_TITLE_NAME})"
    # The name ends the line, or is followed by punctuation, a number, a
    # placeholder, a wide gap or the next label.
    rf"(?=[ \t]*(?:$|[,;\[\d])|[ \t]{{2,}}|{_NEXT_LABEL})",
    re.M,
)

# A mail-merge field that failed to render, with the real value interleaved into
# the field's name: "Loan Number «L0o2a1n45ID6»39 83". The digits are the value,
# scattered inside the brackets and spilling after them, so the whole run goes.
_MERGE_FIELD_RE = re.compile(r"«[^»\n]*\d[^»\n]*»(?:[ \t]*\d+)*")


@dataclass(frozen=True, slots=True)
class PrivateTerm:
    """A value redacted wherever it appears: a ``name`` becomes ``[NAME]``, a
    ``number`` (digits only) becomes ``[ACCT ••1234]``."""

    value: str
    kind: Literal["name", "number"]


@dataclass(slots=True)
class ScrubReport:
    """How many redactions fired, by category. Safe to log — counts only.

    `detected` holds the values the positional rules were sure of (a labelled
    name, the name above an address, a short labelled account number), so the
    caller can save them as private terms. It is personal data: kept out of
    `summary()` and `repr`, never logged.
    """

    counts: dict[str, int] = field(default_factory=dict)
    detected: set[PrivateTerm] = field(default_factory=set, repr=False)

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def summary(self) -> str:
        """Compact ``account=3 phone=2`` rendering for log lines."""
        if not self.counts:
            return "none"
        return " ".join(f"{k}={v}" for k, v in sorted(self.counts.items()))


# ── public API ──────────────────────────────────────────────────────────────


def for_llm(
    text: str,
    kind: Kind,
    *,
    keep_terms: Sequence[str] = (),
    redact_terms: Sequence[PrivateTerm] = (),
) -> tuple[str, ScrubReport]:
    """Redact text on its way to a model. The only way text reaches one.

    - ``document``: a document's text, a router peek or rendered table samples.
      Identifier, name and address rules.
    - ``description``: one memo, journal description or filename. The address
      rules are skipped because merchant strings legitimately look like
      addresses ("1200 BROADWAY MARKET" is a store, not a mailing address), and
      over-redacting them costs the classifier the signal it needs.

    Tables have their identifier columns masked by `redact_columns` first, then
    their rendered text goes through here as a ``document``.

    `keep_terms` (account names) survive every rule; `redact_terms` (the
    private terms list) are removed first, and win over a keep term that
    contains one. Callers load both: this module has no database.

    Returns the scrubbed text and a report of counts and detected values.
    """
    return _scrub(
        text, keep_terms=keep_terms, redact_terms=redact_terms, addresses=kind == "document"
    )


def last4(value: str) -> str:
    """Return a ``••1234`` mask, or ``••••`` when fewer than 4 digits are present."""
    digits = re.sub(r"\D", "", value)
    return f"{MASK}{digits[-4:]}" if len(digits) >= 4 else f"{MASK}{MASK}"


def normalize_header(value: object) -> str:
    """Fold a spreadsheet header to its comparable form.

    ``Post Date``, ``post_date``, ``POST-DATE`` and ``Post.Date`` are the same
    column wearing four hats. `app.services.statement_mapper` matches its column
    aliases through this too, so both modules agree on what a header "is".
    """
    text = "" if value is None else str(value)
    return re.sub(r"[\s_\-./#]+", " ", text).strip().lower()


_SENSITIVE_HEADERS = frozenset(normalize_header(a) for a in SENSITIVE_COLUMN_ALIASES)


def is_sensitive_column(header: object) -> bool:
    """True when a column's header names it an identifier column."""
    return normalize_header(header) in _SENSITIVE_HEADERS


def looks_like_bare_identifier(text: str) -> bool:
    """True for a value that is only a long run of digits — an ID, not a number.

    Money carries a decimal ("54.20") and dates carry separators in date positions,
    so both are left readable. Six digits is the floor: shorter runs are as likely
    to be a whole-dollar amount as a reference.
    """
    stripped = text.strip()
    if not stripped or _DATE_LIKE_RE.match(stripped) or "/" in stripped:
        return False
    if not re.fullmatch(r"[\d-]+", stripped):
        return False
    return len(re.sub(r"\D", "", stripped)) >= 6


def redact_columns(
    headers: Sequence[object],
    rows: Sequence[Sequence[object]],
    *,
    mask_bare_identifiers: bool = False,
) -> tuple[list[list[str]], ScrubReport]:
    """Mask identifier columns by header name, before any pattern rule runs.

    Structural redaction, not pattern matching: the header names the column, so
    masking does not depend on the value's length or punctuation. A 7-digit
    account number and a 16-digit one are both reduced to their last 4 — which
    `app.agents.router` still needs to match a statement to its account.

    Only cells containing a digit are masked. A column headed ``Account`` may
    hold the account's *name* ("Bank OZK Checking"), and that is a routing signal
    the orchestrator depends on, not an identifier.

    `mask_bare_identifiers` adds a value-shape rule on top, for callers handling a
    file whose headers are not recognized at all — "Numero de Cuenta" is an account
    column that no alias list knows, and its digits may be too few for the generic
    rule to catch. Off by default: on a known layout the header is the better
    signal, and this would also mask a whole-dollar amount.
    """
    report = ScrubReport()
    sensitive = {i for i, h in enumerate(headers) if is_sensitive_column(h)}

    out: list[list[str]] = []
    for row in rows:
        redacted: list[str] = []
        for i, cell in enumerate(row):
            text = "" if cell is None else str(cell)
            by_header = i in sensitive and any(c.isdigit() for c in text)
            by_shape = mask_bare_identifiers and looks_like_bare_identifier(text)
            if by_header or by_shape:
                redacted.append(last4(text))
                report.counts["column"] = report.counts.get("column", 0) + 1
            else:
                redacted.append(text)
        out.append(redacted)
    return out, report


# ── rule engine ─────────────────────────────────────────────────────────────


def _scrub(
    text: str,
    *,
    keep_terms: Sequence[str],
    redact_terms: Sequence[PrivateTerm],
    addresses: bool,
) -> tuple[str, ScrubReport]:
    report = ScrubReport()
    if not text:
        return text, report

    # Private terms run before keep_terms are parked, so a private name wins
    # over an account name that happens to contain it ("Doe Family Checking").
    # Privacy beats source-account matching; the account can be renamed.
    # Numbers go before every digit rule, so a short account number is masked
    # the same way wherever it appears.
    working = _apply_private_names(
        text, [t.value for t in redact_terms if t.kind == "name"], report
    )
    working = _apply_private_numbers(
        working, [t.value for t in redact_terms if t.kind == "number"], report
    )

    working, parked = _park_keep_terms(working, keep_terms)

    # Order matters: every specific rule runs before the generic long-number
    # catch-all, or that rule eats the digits the specific ones key off. A phone
    # number and a ZIP+4 are both just long digit runs until proven otherwise.
    working = _sub_literal(_SSN_RE, "[SSN]", working, report, "ssn")
    working = _sub_callback(_PAN_RE, _replace_pan, working, report, "card")
    working = _sub_callback(
        _LABELLED_ID_RE, partial(_replace_labelled_id, report=report), working, report, "account"
    )
    working = _sub_callback(
        _P2P_COUNTERPARTY_RE, _replace_p2p_counterparty, working, report, "counterparty"
    )
    working = _sub_callback(
        _P2P_CAPS_COUNTERPARTY_RE, _replace_p2p_counterparty, working, report, "counterparty"
    )
    working = _sub_callback(
        _LABELLED_NAME_RE, partial(_replace_labelled_name, report=report), working, report, "name"
    )
    working = _sub_literal(_EMAIL_RE, "[EMAIL]", working, report, "email")
    working = _sub_literal(_PHONE_RE, "[PHONE]", working, report, "phone")

    if addresses:
        working = _sub_literal(_MERGE_FIELD_RE, "[FIELD]", working, report, "field")
        working = _sub_literal(_PO_BOX_RE, "[ADDRESS]", working, report, "address")
        working = _sub_literal(_STREET_SPACED_RE, "[ADDRESS]", working, report, "address")
        working = _sub_literal(_STREET_GLUED_RE, "[ADDRESS]", working, report, "address")
        working = _sub_literal(_CITY_STATE_ZIP_RE, "[CITY, ST ZIP]", working, report, "address")
        working = _sub_literal(
            _ADDRESS_GAP_RE, "[ADDRESS] [CITY, ST ZIP]", working, report, "address"
        )
        # After the address rules: the anchor is the [ADDRESS] they leave behind.
        working = _redact_name_above_address(working, report)

    working = _sub_literal(_URL_RE, "[URL]", working, report, "url")
    working = _sub_callback(
        _PREFIXED_ID_RE, lambda m: f"[ACCT {last4(m.group())}]", working, report, "account"
    )
    working = _sub_callback(_LONG_NUMBER_RE, _replace_long_number, working, report, "number")

    return _restore_keep_terms(working, parked), report


def _apply_private_names(text: str, terms: Sequence[str], report: ScrubReport) -> str:
    """Redact private names and street addresses, matched literally.

    Longest first, so "Jane Doe" is replaced as one unit instead of leaving
    "Jane " beside a "[NAME]".

    Whitespace inside a term is treated as optional, because some PDFs extract
    with the spaces stripped — a term "Jane Quinn" has to match "JANEQUINN" too.
    """
    for term in sorted({t for t in terms if t}, key=len, reverse=True):
        pattern = r"\s*".join(re.escape(token) for token in term.split())
        text, hits = re.subn(pattern, "[NAME]", text, flags=re.IGNORECASE)
        if hits:
            report.counts["identity"] = report.counts.get("identity", 0) + hits
    # Adjacent terms ("Jane Quinn" then "Doe") leave "[NAME][NAME]".
    return re.sub(r"\[NAME\](?:[ \t]*\[NAME\])+", "[NAME]", text)


def _apply_private_numbers(text: str, numbers: Sequence[str], report: ScrubReport) -> str:
    """Redact private account, member and loan numbers, keeping the last 4.

    The digits may be split by single spaces or dashes ("123-4567"), but never
    sit inside a longer number or an amount ("$1234567.00", "1234567.89").
    """
    for digits in sorted({n for n in numbers if n}, key=len, reverse=True):
        pattern = r"(?<![\d$])(?<!\d[.,])" + r"[ -]?".join(digits) + r"(?![.,]?\d)"
        text, hits = re.subn(pattern, f"[ACCT {last4(digits)}]", text)
        if hits:
            report.counts["identity"] = report.counts.get("identity", 0) + hits
    return text


def _park_keep_terms(text: str, keep_terms: Sequence[str]) -> tuple[str, list[str]]:
    """Swap each keep_term occurrence for a sentinel so no rule can chew on it.

    Longest first, so "Bank OZK Checking" is parked whole rather than leaving a
    " Checking" fragment behind for a later rule to mangle.
    """
    parked: list[str] = []

    def park(match: re.Match[str]) -> str:
        parked.append(match.group(0))
        return _SENTINEL.format(len(parked) - 1)

    for term in sorted({t.strip() for t in keep_terms if t and t.strip()}, key=len, reverse=True):
        text = re.sub(re.escape(term), park, text, flags=re.IGNORECASE)
    return text, parked


def _restore_keep_terms(text: str, parked: list[str]) -> str:
    return _SENTINEL_RE.sub(lambda m: parked[int(m.group(1))], text)


def _sub_literal(
    pattern: re.Pattern[str], replacement: str, text: str, report: ScrubReport, category: str
) -> str:
    new_text, hits = pattern.subn(replacement, text)
    if hits:
        report.counts[category] = report.counts.get(category, 0) + hits
    return new_text


def _sub_callback(
    pattern: re.Pattern[str], replacer, text: str, report: ScrubReport, category: str
) -> str:
    """Like `_sub_literal`, but only counts matches the replacer actually changed.

    The Luhn, already-masked, and date guards all decline a match by returning it
    untouched, and a declined match is not a redaction.
    """

    def counted(match: re.Match[str]) -> str:
        result = replacer(match)
        if result != match.group(0):
            report.counts[category] = report.counts.get(category, 0) + 1
        return result

    return pattern.sub(counted, text)


def _replace_pan(match: re.Match[str]) -> str:
    """Mask a card number only when it passes Luhn.

    Luhn is what makes this rule deterministic and safe: a 16-digit ACH trace
    number or a mail-routing barcode fails the check and falls through to the
    generic long-number rule, while a real PAN is always caught. Length alone
    would only guess.
    """
    raw = match.group(0)
    return f"[CARD {last4(raw)}]" if _luhn_ok(raw) else raw


def _replace_labelled_id(match: re.Match[str], report: ScrubReport) -> str:
    """Keep the label and qualifier, mask the value.

    The label matters — the orchestrator reads "Account Number ••7890" as an
    account reference and can still match on the last 4.
    """
    label, qualifier, separator, value = match.groups()
    # Already masked by an earlier rule (or by a previous scrub of the same
    # text): leave it alone so scrubbing stays idempotent.
    digits = re.sub(r"\D", "", value)
    if MASK in value or len(digits) < 4:
        return match.group(0)
    # A short number in full (no masking X's) is worth catching everywhere: unlabelled,
    # nothing else would find it. 9+ digits are caught by the long-number rule anyway,
    # and under 6 is a last-4 or too likely to be a year or an amount.
    if 6 <= len(digits) <= 8 and re.fullmatch(r"[\d -]+", value):
        report.detected.add(PrivateTerm(digits, "number"))
    return f"{label}{qualifier or ''}{separator or ' '}[ACCT {last4(value)}]"


def _replace_p2p_counterparty(match: re.Match[str]) -> str:
    """Mask the name run after a P2P rail, keeping the rail and everything after it.

    The counterparty's city is swallowed along with the name — "Zach John New York"
    all becomes ``[NAME]`` — which is the right call: on a person-to-person transfer
    the city identifies the person, not a merchant location worth classifying on.
    """
    name = match.group("name")
    if MASK in name or "[NAME]" in name:
        return match.group(0)
    prefix = match.group(0)[: match.start("name") - match.start(0)]
    return f"{prefix} [NAME]"


def _replace_labelled_name(match: re.Match[str], report: ScrubReport) -> str:
    """Keep the label, mask the name: "Borrower: [NAME]"."""
    label, name = match.groups()
    if _is_business(name):
        return match.group(0)
    report.detected.add(PrivateTerm(_clean_name(name), "name"))
    return f"{label.rstrip()} [NAME]"


def _clean_name(name: str) -> str:
    return name.strip().rstrip(".,")


# Business words long enough to spot at the end of a glued name ("NEWREZLLC").
# The short ones ("CO", "NA", "LP") would match the end of a person's name.
_GLUED_BUSINESS_SUFFIXES = tuple(w for w in _BUSINESS_WORDS if len(w) >= 3)


def _is_business(name: str) -> bool:
    words = [w.strip(".,").upper() for w in name.split()]
    if any(w in _BUSINESS_WORDS for w in words):
        return True
    # A PDF that strips spaces glues the suffix on: "NEWREZLLC", "ACMEMORTGAGE".
    return len(words) == 1 and words[0].endswith(_GLUED_BUSINESS_SUFFIXES)


def _redact_name_above_address(text: str, report: ScrubReport) -> str:
    """Mask the name on the line directly above a mailing address.

    An address block is a name, a street and a city line, so once the address
    rules have found the street, the line above it is the addressee. Only a
    name-shaped line, or a name-shaped start before the next column's label, is
    masked; a business name ("SHELLPOINT MORTGAGE SERVICING") is left alone.
    """
    lines = text.split("\n")
    for i in range(len(lines) - 1):
        if not lines[i + 1].lstrip().startswith("[ADDRESS]"):
            continue
        line = lines[i]
        if _NAME_LINE_RE.fullmatch(line):
            if _is_business(line):
                continue
            lines[i] = "[NAME]"
            report.detected.add(PrivateTerm(_clean_name(line), "name"))
        elif (m := _NAME_BEFORE_LABEL_RE.match(line)) and not _is_business(m.group(2)):
            lines[i] = f"{m.group(1)}[NAME]{line[m.end():]}"
            report.detected.add(PrivateTerm(_clean_name(m.group(2)), "name"))
        else:
            continue
        report.counts["name"] = report.counts.get("name", 0) + 1
    return "\n".join(lines)


def _replace_long_number(match: re.Match[str]) -> str:
    raw = match.group(0)
    return raw if _DATE_LIKE_RE.match(raw) else f"[NUM {last4(raw)}]"


def is_card_number(value: str) -> bool:
    """True for 13–19 digits that pass Luhn: a real card number."""
    digits = re.sub(r"\D", "", value)
    return 13 <= len(digits) <= 19 and _luhn_ok(digits)


def _luhn_ok(value: str) -> bool:
    digits = [int(c) for c in value if c.isdigit()]
    if len(digits) < 13:
        return False
    total = 0
    for i, digit in enumerate(reversed(digits)):
        if i % 2:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0
