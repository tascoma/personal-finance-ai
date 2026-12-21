from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel
from pydantic_ai import Agent, ModelRetry, RunContext

INSTRUCTIONS = (
    "Extract ALL pay periods found in the document — some paystubs include "
    "more than one period (e.g. current period on page 1, prior period on page 2). "
    "For each period, preserve the exact payroll labels "
    "(e.g. 'REGULAR EARNING', 'ROTH 401K', 'INS MED U PT', 'FEDERAL TAX'). "
    "Classify each line as earning, deduction, tax, or net_pay, by the section it's "
    "printed in. The same label can be printed under both earnings and deductions "
    "(e.g. 'CO STK CONT', stock the employer pays for): return both lines. "
    "Within a period, earnings less deductions and taxes equal net pay. Do not sum "
    "or transform amounts. Omit any line item whose amount is zero."
)


class PaystubLine(BaseModel):
    label: str
    amount: Decimal
    kind: Literal["earning", "deduction", "tax", "net_pay"]


class ExtractedPaystub(BaseModel):
    pay_date: date
    lines: list[PaystubLine]
    gross_pay: Decimal
    net_pay: Decimal

    def imbalance(self) -> Decimal:
        """Earnings less every other line, net pay included. Zero when no line is missing."""
        return sum((x.amount if x.kind == "earning" else -x.amount for x in self.lines), Decimal("0"))


class ExtractedPaystubs(BaseModel):
    paystubs: list[ExtractedPaystub]


paystub_agent = Agent(name="paystub_extractor", output_type=ExtractedPaystubs, instructions=INSTRUCTIONS)


@paystub_agent.output_validator
def check_balance(ctx: RunContext[None], output: ExtractedPaystubs) -> ExtractedPaystubs:
    """Send a paystub that doesn't add up back to the model. The last try is let through:
    parsing flags it for review, which is more use than a failed document."""
    off = [f"{p.pay_date}: off by {p.imbalance()}" for p in output.paystubs if p.imbalance() != 0]
    if off and ctx.retry < ctx.max_retries:
        raise ModelRetry(
            "Earnings less deductions and taxes must equal net pay, but they don't for "
            f"{'; '.join(off)}. Look for a line you left out, added or put under the wrong kind, "
            "such as a label printed under both earnings and deductions. Don't change amounts to fit."
        )
    return output
