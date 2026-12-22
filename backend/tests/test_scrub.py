"""Unit tests for the deterministic PII/PCI scrubber.

These are pure-function tests — no DB or fixtures needed. Private terms are
passed in as `redact_terms`, the way callers load them from the `terms` table.
"""

import pytest

from app.services.scrub import (
    PrivateTerm,
    for_llm,
    is_sensitive_column,
    normalize_header,
    redact_columns,
)


def scrubbed(text: str, **kwargs) -> str:
    """A document scrub, without the report — most cases only care about the text."""
    return for_llm(text, "document", **kwargs)[0]


def scrubbed_description(text: str, **kwargs) -> str:
    return for_llm(text, "description", **kwargs)[0]


# ── card numbers (PCI) ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "pan",
    [
        "4111111111111111",       # Visa test PAN
        "4111 1111 1111 1111",
        "4111-1111-1111-1111",
        "5555555555554444",       # Mastercard test PAN
        "378282246310005",         # Amex test PAN, 15 digits
    ],
)
def test_luhn_valid_pans_are_masked_to_last4(pan):
    assert scrubbed(f"PAYMENT {pan} POSTED") == "PAYMENT [CARD ••" + pan[-4:] + "] POSTED"


def test_non_luhn_long_run_is_not_labelled_as_a_card():
    # A 16-digit ACH trace number. Luhn is what separates it from a real PAN —
    # length alone would guess. It still gets masked, just not as a card.
    out = scrubbed("REF 1234567890123456 posted")
    assert "[CARD" not in out
    assert out == "REF [NUM ••3456] posted"


# ── labelled identifiers ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Account Number 1234567890", "Account Number [ACCT ••7890]"),
        # pdfplumber collapses the label into one token on real statements.
        ("AccountNumber 1234567890", "AccountNumber [ACCT ••7890]"),
        ("Emp #: 123456789", "Emp #: [ACCT ••6789]"),
        ("Acct No. 55512345", "Acct No. [ACCT ••2345]"),
        ("Loan number 998877665", "Loan number [ACCT ••7665]"),
        ("Member ID 4455667788", "Member ID [ACCT ••7788]"),
    ],
)
def test_labelled_identifiers_keep_their_label_and_last4(text, expected):
    assert scrubbed(text) == expected


def test_short_identifier_values_are_left_alone():
    # Fewer than 4 digits carries no identifying weight and may be a real datum.
    assert scrubbed("Account 12") == "Account 12"


def test_already_masked_deposit_reference_survives_intact():
    # Payroll providers print the net-pay destination pre-masked, and the
    # orchestrator matches a paystub to its deposit account on exactly this.
    assert scrubbed("Direct Deposit XXXXXX1234 net pay") == "Direct Deposit XXXXXX1234 net pay"


# ── generic long digit runs ─────────────────────────────────────────────────


def test_mail_routing_barcode_is_masked():
    assert scrubbed("1-234-56789-1234567-123-456-789-012-345") == "[NUM ••2345]"


def test_csv_trace_number_is_masked():
    assert scrubbed_description("SQ *COFFEE 8829384719283 0429") == "SQ *COFFEE [NUM ••9283] 0429"


def test_trailing_comma_does_not_shield_a_long_run():
    # The digest peek renders as "Description=REF 8829384719283, ChkRef=".
    assert scrubbed_description("REF 8829384719283, next") == "REF [NUM ••9283], next"


@pytest.mark.parametrize(
    "text,expected",
    [
        # A leading dash must not hide an identifier.
        ("ACCT-1234567890", "ACCT-[ACCT ••7890]"),
        ("Card No-4111111111111111", "Card No-[CARD ••1111]"),
    ],
)
def test_dash_separated_identifiers_are_masked(text, expected):
    assert scrubbed(text) == expected


def test_long_amount_without_thousands_separators_is_not_masked():
    # Ten integer digits followed by cents is money, not an identifier.
    assert scrubbed("Balance 1234567890.55") == "Balance 1234567890.55"


# ── things that must never be touched ───────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "Total pay $1,234.56",
        "Gross 12,345.00 Net 9,876.54",
        "45.00",
        "Statement Date 04/30/2026",
        "Posted 2026-04-30",
        "Period 04-30-2026 to 05-31-2026",
        "INS MED U PT",
        "REGULAR EARNING",
        "ROTH 401K",
        "Account 12",
    ],
)
def test_amounts_dates_and_payroll_labels_pass_through_unchanged(text):
    assert scrubbed(text) == text


# ── private terms ───────────────────────────────────────────────────────────


def names(*values: str) -> list[PrivateTerm]:
    return [PrivateTerm(v, "name") for v in values]


def test_private_names_are_matched_literally_and_case_insensitively():
    assert scrubbed("Pay to JANE DOE only", redact_terms=names("Jane Doe")) == "Pay to [NAME] only"


def test_longest_private_name_wins():
    # "Doe" alone would leave "Jane [NAME]" behind.
    assert scrubbed("Jane Doe", redact_terms=names("Doe", "Jane Doe")) == "[NAME]"


def test_private_names_beat_keep_terms():
    # An account the user named after themselves: privacy wins, and they can
    # rename the account if source-account matching suffers.
    out = scrubbed(
        "Doe Family Checking", keep_terms=["Doe Family Checking"], redact_terms=names("Doe")
    )
    assert out == "[NAME] Family Checking"


def test_no_private_terms_is_a_no_op():
    assert scrubbed("Jane Doe") == "Jane Doe"


@pytest.mark.parametrize(
    "text",
    ["Member 1234567 transfer", "REF 123-4567", "loan 123 4567 paid"],
)
def test_private_numbers_are_masked_with_their_last4(text):
    out = scrubbed(text, redact_terms=[PrivateTerm("1234567", "number")])
    assert "[ACCT ••4567]" in out
    assert "123" not in out.replace("••4567", "")


@pytest.mark.parametrize("text", ["81234567", "12345678", "$1234567.00 wire", "1234567.89"])
def test_private_numbers_never_bite_into_a_longer_number(text):
    assert scrubbed(text, redact_terms=[PrivateTerm("1234567", "number")]) == text


def test_private_numbers_apply_to_descriptions_too():
    out = scrubbed_description("XFER TO 1234567", redact_terms=[PrivateTerm("1234567", "number")])
    assert out == "XFER TO [ACCT ••4567]"


# ── what the rules detect ───────────────────────────────────────────────────


def test_detected_values_are_reported_but_never_summarized():
    _, report = for_llm(
        "JANE Q DOE\n123 MAIN ST\nSPRINGFIELD, IL 62701\nMember # 1234567", "document"
    )
    assert report.detected == {PrivateTerm("JANE Q DOE", "name"), PrivateTerm("1234567", "number")}
    assert "DOE" not in report.summary()
    assert "1234567" not in report.summary()
    assert "DOE" not in repr(report)


def test_labelled_names_are_detected_without_trailing_punctuation():
    _, report = for_llm("Borrower: JANE DOE JR.", "description")
    assert report.detected == {PrivateTerm("JANE DOE JR", "name")}


@pytest.mark.parametrize(
    "text",
    [
        "Account Number 123456789",  # 9+ digits: the long-number rule catches it anyway
        "Account Number XXXXXX1234",  # already masked on the statement
        "Card ending 1234",  # a last-4 isn't secret, and 4 digits are too common
    ],
)
def test_long_masked_and_last4_numbers_are_not_detected(text):
    _, report = for_llm(text, "document")
    assert not report.detected


# ── keep_terms ──────────────────────────────────────────────────────────────


def test_keep_terms_and_last4_both_survive():
    # Both halves of the orchestrator's source-account match.
    out = scrubbed(
        "Chase Sapphire Reserve ending 1234", keep_terms=["Chase Sapphire Reserve"]
    )
    assert "Chase Sapphire Reserve" in out
    assert "1234" in out


def test_keep_term_is_protected_from_the_address_rule():
    out = scrubbed("500 Terrace Bank Checking deposit", keep_terms=["500 Terrace Bank Checking"])
    assert out == "500 Terrace Bank Checking deposit"


# ── contact details and addresses ───────────────────────────────────────────


@pytest.mark.parametrize(
    "text,expected",
    [
        ("SSN 123-45-6789", "SSN [SSN]"),
        ("reach us at a.b+c@example.com", "reach us at [EMAIL]"),
        ("Call 555-123-4567", "Call [PHONE]"),
        ("Call (555) 123-4567", "Call [PHONE]"),
        ("Call +1 555.123.4567", "Call [PHONE]"),
        ("see www.bank.example", "see [URL]"),
        ("see https://bank.example/x?y=1", "see [URL]"),
        ("P.O. Box 12345", "[ADDRESS]"),
        ("PO BOX 999", "[ADDRESS]"),
        ("1234 N MAIN ST APT#305", "[ADDRESS]"),
        ("77 Oak Avenue Suite 200", "[ADDRESS]"),
        ("SPRINGFIELD, IL 62704", "[CITY, ST ZIP]"),
        ("Springfield IL 62704-1234", "[CITY, ST ZIP]"),
    ],
)
def test_contact_and_address_rules(text, expected):
    assert scrubbed(text) == expected


@pytest.mark.parametrize(
    "unit",
    ["C#211", "#211", "APT 4B", "Apt#305", "Ste B", "Unit 12", "Bldg 2"],
)
def test_unit_numbers_are_redacted_with_the_street(unit):
    # "C#211" is a real apartment number off a paystub and carries no APT keyword.
    out = scrubbed(f"123 MAIN ST {unit} BENTONVILLE, AR 72712")
    assert out == "[ADDRESS] [CITY, ST ZIP]"


@pytest.mark.parametrize(
    "text",
    [
        # The street suffix must be a whole token, not the tail of a word:
        # "100 Interest" is <100> <Intere> <st> to a careless pattern.
        "Total 100 Interest",
        "Escrow 250 Adjustment",
        "Payment 30 Days",
    ],
)
def test_street_suffix_does_not_match_the_tail_of_an_ordinary_word(text):
    assert scrubbed(text) == text


@pytest.mark.parametrize(
    "text,expected",
    [
        # Some servicers' PDFs extract with every space stripped.
        ("PropertyAddress: 6203S37THST", "PropertyAddress: [ADDRESS]"),
        ("ROGERSAR72758", "[CITY, ST ZIP]"),
        ("Dallas,TX75379-9063", "[CITY, ST ZIP]"),
    ],
)
def test_space_collapsed_addresses_are_redacted(text, expected):
    assert scrubbed(text) == expected


def test_glued_identifier_is_not_mistaken_for_an_account_number():
    # "LoanNumber:6203S37THST" is the property address glued to a label. Masking
    # the leading digits would mangle it and report a bogus last-4.
    out = scrubbed("LoanNumber:6203S37THST")
    assert "[ACCT" not in out
    assert "S37THST" not in out


def test_private_names_match_across_stripped_whitespace():
    # A term "Jane Quinn" has to match a PDF that extracted as "JANEQUINN",
    # so whitespace inside a term is treated as optional.
    assert scrubbed("JANEQUINNDOE", redact_terms=names("Jane Quinn")) == "[NAME]DOE"


def test_adjacent_name_placeholders_collapse():
    assert scrubbed("JANEQUINNDOE", redact_terms=names("Jane Quinn", "Doe")) == "[NAME]"
    assert scrubbed("Jane Quinn Doe", redact_terms=names("Jane Quinn", "Doe")) == "[NAME]"


def test_unit_number_is_redacted_without_a_trailing_city():
    assert scrubbed("123 MAIN ST C#211") == "[ADDRESS]"


def test_address_gap_collapse_will_not_swallow_money():
    # The gap rule is bounded: a `$` between the fragments means it is not a unit.
    out = scrubbed("123 MAIN ST $1,234.56 BENTONVILLE, AR 72712")
    assert "$1,234.56" in out


def test_address_rules_never_span_a_line_break():
    # A match crossing a newline welds two unrelated lines together and takes the
    # content between them with it.
    text = "Deposit Date: 05/21/2026\n123 MAIN ST BENTONVILLE, AR 72712\nNet Pay $2,534.32"
    out = scrubbed(text)
    assert out.count("\n") == 2
    assert out.splitlines()[0] == "Deposit Date: 05/21/2026"
    assert out.splitlines()[2] == "Net Pay $2,534.32"


def test_street_rule_does_not_eat_a_date_that_precedes_an_address():
    # Real paystub layout: the mailing address follows the deposit date on the
    # same line, so a naive street rule matches from the year and destroys it.
    # `pay_date` is the extractor's whole job — the date has to survive.
    out = scrubbed("Deposit Date: 05/21/2026 123 MAIN ST C#211 BENTONVILLE, AR 72712")
    assert "05/21/2026" in out
    assert "123 MAIN ST" not in out
    assert "BENTONVILLE" not in out


def test_scrub_description_leaves_merchant_names_that_look_like_addresses():
    # "1200 MARKET ST DELI" is a store name, not a mailing address. The
    # classifier needs it, so a description scrub skips the address rules — while
    # the same string inside a document body is treated as an address.
    assert scrubbed_description("1200 MARKET ST DELI") == "1200 MARKET ST DELI"
    assert scrubbed("1200 MARKET ST DELI") == "[ADDRESS] DELI"


# ── report ──────────────────────────────────────────────────────────────────


def test_report_counts_by_category():
    _, report = for_llm("Call 555-123-4567 or email a@b.co, acct no 1234567890", "document")
    assert report.counts == {"phone": 1, "email": 1, "account": 1}
    assert report.total == 3


def test_report_does_not_count_declined_matches():
    # Both a date and a non-Luhn run are matched by a rule but declined by its
    # guard. A declined match is not a redaction.
    _, report = for_llm("Period 04-30-2026", "document")
    assert report.counts == {}
    assert report.summary() == "none"


def test_report_summary_is_sorted_and_compact():
    _, report = for_llm("Call 555-123-4567 and 555-987-6543, ssn 123-45-6789", "document")
    assert report.summary() == "phone=2 ssn=1"


# ── idempotence ─────────────────────────────────────────────────────────────


# ── identifier columns (structural redaction) ───────────────────────────────


# The bank's own export is 10 digits, which the generic 9+ digit rule happens to
# catch. Nothing about that is a design: 7 and 8 digits passed through in full
# before `redact_columns`, and they are the cases that matter here.
@pytest.mark.parametrize(
    "account",
    ["1234", "2122902", "21229022", "212290221", "2122902212", "1234567890123456", "212-2212"],
)
def test_identifier_columns_are_masked_at_every_length(account):
    headers = ["Account Number", "Post Date", "Description", "Amount"]
    rows, report = redact_columns(headers, [[account, "7/30/2026", "PAYROLL", "2541.90"]])

    assert rows[0][0] == f"••{account[-4:].lstrip('-')}"
    assert report.counts["column"] == 1
    # The full value is gone unless it was only ever 4 digits to begin with.
    if len(account.replace("-", "")) > 4:
        assert account not in rows[0][0]


def test_identifier_column_with_too_few_digits_is_fully_masked():
    rows, _ = redact_columns(["Account Number"], [["12"]])
    assert rows[0][0] == "••••"


@pytest.mark.parametrize(
    "header",
    ["Account Number", "account_no", "ACCT#", "Card Number", "Check", "ChkRef", "Routing Number"],
)
def test_sensitive_headers_are_recognized_however_they_are_written(header):
    assert is_sensitive_column(header)
    rows, _ = redact_columns([header], [["2122902212"]])
    assert rows[0][0] == "••2212"


@pytest.mark.parametrize("header", ["Description", "Amount", "Date", "Post Date", "Balance", "Debit"])
def test_transaction_columns_are_left_alone(header):
    assert not is_sensitive_column(header)
    rows, report = redact_columns([header], [["2122902212"]])
    assert rows[0][0] == "2122902212"
    assert report.total == 0


def test_account_column_holding_a_name_is_not_masked():
    # An "Account" column may hold the account's name, which is the signal the
    # orchestrator matches a statement on. Only values with digits are identifiers.
    rows, report = redact_columns(["Account"], [["Bank OZK Checking"]])
    assert rows[0][0] == "Bank OZK Checking"
    assert report.total == 0


@pytest.mark.parametrize(
    "value,masked",
    [
        ("21229022", True),        # bare identifier
        ("2122902212", True),
        ("212-2212", True),
        ("327676", True),
        ("2026-03-01", False),     # a date, which the agent needs to recognize
        ("7/30/2026", False),
        ("54.20", False),          # money keeps its decimal
        ("1200.00", False),
        ("2541", False),           # too short to tell from a whole-dollar amount
        ("SUPERMERCADO", False),
        ("", False),
    ],
)
def test_bare_identifier_masking_for_unrecognized_headers(value, masked):
    # Used only when the header row itself is unknown, so the value's shape is the
    # only signal left. "Numero de Cuenta" is in no alias list.
    rows, _ = redact_columns(["Numero de Cuenta"], [[value]], mask_bare_identifiers=True)
    assert (rows[0][0] != value) is masked


def test_bare_identifier_masking_is_off_by_default():
    rows, _ = redact_columns(["Numero de Cuenta"], [["21229022"]])
    assert rows[0][0] == "21229022"


def test_normalize_header_folds_separators_and_case():
    assert normalize_header("Post Date") == "post date"
    assert normalize_header("post_date") == "post date"
    assert normalize_header("POST-DATE") == "post date"
    assert normalize_header(None) == ""


def test_labelled_id_rule_handles_the_tabular_equals_form():
    # A digest peek renders as "Account Number=21229022". Eight digits is under the
    # generic rule's floor, so the label is the only thing that can catch it.
    assert "[ACCT ••9022]" in scrubbed("Account Number=21229022, Post Date=7/30/2026")
    assert "21229022" not in scrubbed("Account Number=21229022")


# ── peer-to-peer counterparty names ─────────────────────────────────────────


def test_p2p_counterparty_name_is_redacted():
    text = "XX3178 MT DDA DEBIT VENMO  Zach John New York NY CNP TX 327676"
    result = scrubbed_description(text)
    assert "Zach John" not in result
    assert "[NAME]" in result
    # The rail and the trailing references survive — they are what the classifier
    # reads to recognize this as a peer-to-peer transfer.
    assert "VENMO" in result and "CNP TX" in result


def test_p2p_rule_skips_rail_protocol_words_to_find_the_name():
    assert scrubbed_description("ZELLE PAYMENT FROM John Smith") == "ZELLE PAYMENT FROM [NAME]"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Zelle JANE DOE 555-123-4567", "Zelle [NAME] [PHONE]"),
        ("ZELLE PAYMENT TO JANE Q. O'DOE-SMITH", "ZELLE PAYMENT TO [NAME]"),
        ("DEBIT VENMO  JANE DOE NY CNP TX 327676", "DEBIT VENMO [NAME] CNP TX 327676"),
        ("ZELLE FROM JANE", "ZELLE FROM [NAME]"),
    ],
)
def test_p2p_names_in_capitals_are_redacted(text, expected):
    assert scrubbed_description(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "PAYPAL *SPOTIFY USA 402935",  # mostly shops, which the classifier needs
        "ZELLE TRANSFER CONF# T0ZK12",
        "VENMO PAYMENT 123456 WEB",
        "VENMO CASHOUT 1047963703820",  # CASHOUT is a keyword, and no name follows
        "XX3178 MT DDA DEBIT APPLE CASH SENT 1INFINITELOOP CA VP2P1850 017405",
    ],
)
def test_p2p_rule_does_not_invent_a_name(text):
    assert "[NAME]" not in scrubbed_description(text)


@pytest.mark.parametrize(
    "text",
    [
        "WAL-MART #5837         ROGERS        AR",
        "CHICK-FIL-A #03901     ROGERS        AR",
        "SQ *WILLIAMS FAMOUS FR Bentonville   AR",
        "CLAUDE.AI SUBSCRIPTION SAN FRANCISCO CA",
    ],
)
def test_merchant_descriptions_are_untouched_by_the_p2p_rule(text):
    # Merchant name and city are the classifier's main signal; only P2P rails,
    # where the "merchant" is a person, lose them.
    assert scrubbed_description(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "Account Number 1234567890",
        "PAYMENT 4111111111111111",
        "Card ending in 4111 1111 1111 1111",
        "1234 N MAIN ST SPRINGFIELD, IL 62704 Emp #: 123456789",
        "Call 555-123-4567, ssn 123-45-6789, ref 1234567890123456",
        "VENMO  Zach John New York NY CNP TX 327676",
        "Account Number=21229022",
    ],
)
def test_scrubbing_is_idempotent(text):
    once = scrubbed(text)
    assert scrubbed(once) == once


def test_empty_input():
    assert for_llm("", "document") == ("", for_llm("", "document")[1])
    assert for_llm("", "document")[1].total == 0
    assert scrubbed_description("") == ""


# ── names by position ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "name_line",
    [
        "JANE Q DOE",
        "JANE Q. DOE JR.",
        "Jane Q. Doe",
        "JANEQUINNDOE",  # some PDFs extract the address block with no spaces
        "DIANAQUINNCO",  # ends in a short business word, still a person
    ],
)
def test_name_above_an_address_is_redacted(name_line):
    out = scrubbed(f"{name_line}\n123 MAIN ST\nSPRINGFIELD, IL 62701")
    assert out.splitlines()[0] == "[NAME]"


def test_name_before_the_next_columns_label_is_redacted_and_the_label_kept():
    # A two-column paystub puts the addressee and "Deposit Date:" on one line.
    out = scrubbed("JANE Q DOE JR. Deposit Date: 11/19/2026\n123 MAIN ST SPRINGFIELD, IL 62701")
    assert out.splitlines()[0] == "[NAME] Deposit Date: 11/19/2026"


@pytest.mark.parametrize(
    "line",
    [
        "SHELLPOINT MORTGAGE SERVICING",
        "NEWREZLLC",  # glued: a PDF that strips spaces
        "ACMEMORTGAGE",
        "Wal-Mart Associates, Inc.",
        "NextDueDate 12/01/2026",
        "Amount Due $2,313.56",
    ],
)
def test_business_names_and_figures_above_an_address_are_kept(line):
    assert scrubbed(f"{line}\n123 MAIN ST\nSPRINGFIELD, IL 62701").splitlines()[0] == line


def test_a_name_not_above_an_address_is_left_to_the_other_rules():
    assert scrubbed("REGULAR EARNING\nCHECK DEPOSIT") == "REGULAR EARNING\nCHECK DEPOSIT"


def test_descriptions_skip_the_name_above_address_rule():
    # Descriptions are single lines with no address rules, so there is no anchor.
    assert scrubbed_description("JANE DOE") == "JANE DOE"


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Borrower: JANE Q DOE", "Borrower: [NAME]"),
        ("Co-Borrower: John Smith, Loan 12", "Co-Borrower: [NAME], Loan 12"),
        ("Account Holder: Jane Doe  Statement Date: 11/04/2026", "Account Holder: [NAME]  Statement Date: 11/04/2026"),
        ("Employee Name: JANE DOE Emp #: [NUM ••1234]", "Employee Name: [NAME] Emp #: [NUM ••1234]"),
        ("Name: Jane Doe", "Name: [NAME]"),
        ("Cardholder: JANE DOE", "Cardholder: [NAME]"),
        ("PAY TO THE ORDER OF JANE DOE", "PAY TO THE ORDER OF [NAME]"),
    ],
)
def test_labelled_names_are_redacted(text, expected):
    assert scrubbed(text) == expected
    assert scrubbed_description(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Address, Phone, and Name Changes",  # no colon: not a label
        "Cardholder Agreement",
        "Borrower: SHELLPOINT MORTGAGE SERVICING",  # a business, not a person
        "Name: 123",
    ],
)
def test_name_label_look_alikes_are_kept(text):
    assert scrubbed(text) == text


# ── broken mail-merge fields ────────────────────────────────────────────────


def test_a_merge_field_with_a_value_interleaved_is_redacted():
    # The loan number 0214563983 is scattered through the field name and spills after it.
    # "«CorrAddress3»" goes too: a digit in a field's name is enough, and costs nothing.
    out = scrubbed("Loan Number «L0o2a1n45ID6»39 83 «CorrAddress3»")
    assert out == "Loan Number [FIELD] [FIELD]"


def test_a_merge_field_without_digits_is_kept():
    assert scrubbed("Address N«CurrentServicerFullName»") == "Address N«CurrentServicerFullName»"


@pytest.mark.parametrize("kind", ["document", "description"])
@pytest.mark.parametrize("number", ["Z12345678", "z12345678", "X-12345678", "ABC1235678"])
def test_letter_prefixed_account_numbers_are_masked(kind, number):
    scrubbed, report = for_llm(f"FID BKG SVC LLC MONEYLINE {number} 7WF8S", kind)
    assert scrubbed == "FID BKG SVC LLC MONEYLINE [ACCT ••5678] 7WF8S"
    assert report.counts == {"account": 1}


@pytest.mark.parametrize(
    "text",
    ["ATM WITHDRAWAL ROGERS AR AR000092 005584", "AMAZON RETA* BQ8MG4C33 SEATTLE WA",
     "BP#8517484FIVESTAR QPS", "OZK20261130.csv", "USD1234567.00", "BEST BUY 00011486"],
)
def test_store_order_and_date_codes_are_not_account_numbers(text):
    assert for_llm(text, "description")[0] == text
