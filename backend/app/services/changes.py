"""Changes the assistant proposes: the card that describes each one, and making it once approved.

Only the chat's approval step reaches the functions that write (`app/tools/changes.py`).
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.chat import ChangeField, ProposedChange
from app.services import account as account_service
from app.services import books, mask
from app.services import term as term_service


async def create_account(
    db: AsyncSession, code: int, name: str, kind: books.SuggestedType, category: str
) -> None:
    body = await books.check_account(db, code, name, kind, category)
    await account_service.create_account(db, body)


async def card(
    db: AsyncSession, call_id: str, tool: str, args: Mapping[str, Any]
) -> ProposedChange:
    """What an approval would write, with real names. The fields come from the values the
    write will use; only the reason is the model's own words."""
    if tool != "create_account":
        raise ValueError(f"No card for the tool {tool!r}")
    body = await books.check_account(
        db, args["account_code"], args["name"], args["account_type"], args["category"]
    )
    return ProposedChange(
        id=call_id,
        title="Add an account",
        reason=mask.restore(args["reason"], await term_service.load_aliases(db)),
        fields=[
            ChangeField(label="Name", value=body.account_name),
            ChangeField(label="Code", value=str(body.account_code)),
            ChangeField(label="Type", value=body.account_type),
            ChangeField(label="Category", value=body.sub_category),
            ChangeField(label="Normal balance", value=body.normal_balance),
        ],
        status="pending",
    )
