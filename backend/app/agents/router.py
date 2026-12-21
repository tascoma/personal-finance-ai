"""Routes a batch of uploaded documents: which extractor each needs, and which account it's for.

Given a digest (filename, file extension, and a small content peek) for each
pending document in a period, plus the chart of accounts, returns each
document's resolved type and, where it can tell, its source account.

The agent only decides; `app.workflows.close` builds the prompt, runs the
extractors the plan names, and decides in code whether the classifier runs.
"""
import uuid
from typing import Literal

from pydantic import BaseModel
from pydantic_ai import Agent

ResolvedType = Literal[
    "paystub",
    "bank_statement",
    "credit_card",
    "investment",
    "mortgage_statement",
    "opening_balances",
]


INSTRUCTIONS = (
    "You route documents in a personal-finance bookkeeping pipeline. "
    "You are given the user's chart of accounts plus a batch of uploaded "
    "documents (filename, file extension, and a short text peek of the "
    "content). For every document, return:\n"
    "  - the correct `resolved_type` to use for extraction, and\n"
    "  - the matching `resolved_source_account_code` from the chart of "
    "accounts, or null when no confident match exists.\n\n"
    "Valid `resolved_type` values and how to recognize them:\n"
    "  - paystub: pay-period earnings/deductions, gross pay, net pay, employer name.\n"
    "  - bank_statement: posted deposits and withdrawals on a checking/savings account.\n"
    "  - credit_card: posted charges and payments on a credit-card account.\n"
    "  - investment: brokerage/retirement transactions (buys, sells, dividends).\n"
    "  - mortgage_statement: a mortgage payment breakdown (principal, interest, escrow, taxes, insurance).\n"
    "  - opening_balances: a spreadsheet of opening account balances (columns include account_code and balance).\n\n"
    "Source-account matching rules. The books are double entry, and the source "
    "account is the account on the other side of every row in the document: "
    "the one side every entry from it shares.\n"
    "  - For `bank_statement` and `credit_card`: the account the statement is "
    "about (the one whose transactions are listed). Match on the institution / "
    "product name in the content (e.g., 'Chase Sapphire ending 1234' → the "
    "account named 'Chase Sapphire Reserve'), or on a last-4 of the account "
    "number when present.\n"
    "  - For `paystub`: the checking/savings account the net pay is deposited "
    "into, as named on the stub. If no deposit account is identifiable, return null.\n"
    "  - For `mortgage_statement`: the checking/savings account the payment is "
    "paid FROM, never the loan or mortgage account (principal, interest and "
    "escrow are the other side). Mortgage statements rarely name it: return "
    "null unless the document names the paying account.\n"
    "  - For `investment`: match the brokerage account named in the document.\n"
    "  - For `opening_balances`: the source account is not applicable — "
    "return null.\n"
    "  - When in doubt, return null. Do not guess.\n"
    "Your account is a proposal: when earlier documents of the same type all "
    "used one account, the books' answer is used instead.\n\n"
    "Other rules:\n"
    "  1. Never return `manual` as a `resolved_type` — pick the closest real document type from the content.\n"
    "  2. Return exactly one DocumentPlan per input document, preserving the input `document_id`.\n"
    "  3. Keep `type_reason` and `source_account_reason` to one short sentence each."
)


class AccountChoice(BaseModel):
    account_code: int
    account_name: str
    account_type: str
    sub_category: str | None = None


class DocumentDigest(BaseModel):
    document_id: uuid.UUID
    file_name: str
    file_extension: str
    content_peek: str


class DocumentPlan(BaseModel):
    document_id: uuid.UUID
    resolved_type: ResolvedType
    type_reason: str
    resolved_source_account_code: int | None = None
    source_account_reason: str | None = None


class RoutingPlan(BaseModel):
    steps: list[DocumentPlan]



router_agent = Agent(name="router", output_type=RoutingPlan, instructions=INSTRUCTIONS)
