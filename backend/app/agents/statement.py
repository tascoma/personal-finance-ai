from datetime import date
from decimal import Decimal

from pydantic import BaseModel
from pydantic_ai import Agent

INSTRUCTIONS = (
    "You extract transaction rows from a bank or credit card statement. "
    "Return one row per posted transaction. Skip running balances, headers, "
    "summaries, and pending transactions. Sign amounts: deposits/credits are "
    "positive, withdrawals/charges are negative. Dates use the statement "
    "period's year if the row only shows MM/DD."
)


class ExtractedTxn(BaseModel):
    txn_date: date
    description: str
    amount: Decimal  # signed: positive = money in, negative = money out


class ExtractedStatement(BaseModel):
    transactions: list[ExtractedTxn]


statement_agent = Agent(name="statement_extractor", output_type=ExtractedStatement, instructions=INSTRUCTIONS)
