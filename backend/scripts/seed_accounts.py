"""Load the chart of accounts. Safe to run again: existing account codes are left alone.

Usage (from backend/):
    uv run python -m scripts.seed_accounts

It seeds the database in DATABASE_URL (local Postgres by default).
"""

import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account

# fmt: off
# (code, name, type, sub_category, normal_balance, paystub_mapping, is_memo)
ACCOUNTS = [
    (100101, "Checking – Bank OZK",               "Asset",       "Cash & Cash Equivalents",              "debit",  None,                      False),
    (100102, "Cash on Hand",                       "Asset",       "Cash & Cash Equivalents",              "debit",  None,                      False),
    (100103, "Venmo Balance",                      "Asset",       "Cash & Cash Equivalents",              "debit",  None,                      False),
    (100201, "HSA – Cash",                         "Asset",       "Restricted Cash",                      "debit",  None,                      False),
    (100202, "Escrow Account",                     "Asset",       "Restricted Cash",                      "debit",  None,                      False),
    (110101, "EJ – Brokerage (Single Account)",    "Asset",       "Investments",                          "debit",  None,                      False),
    (110102, "Computer Share – ASPP",              "Asset",       "Investments",                          "debit",  "CO STK CONT|STOCK PURCH", False),
    (110103, "Coinbase – Crypto",                  "Asset",       "Investments",                          "debit",  None,                      False),
    (111101, "EJ – Roth IRA",                      "Asset",       "Retirement & Tax-Advantaged Accounts", "debit",  None,                      False),
    (111102, "Merrill – Roth 401(k)",              "Asset",       "Retirement & Tax-Advantaged Accounts", "debit",  "ROTH 401K",               False),
    # Contributions are invested: HSA – Cash only holds the minimum the provider requires.
    (111103, "HSA – Investments",                  "Asset",       "Retirement & Tax-Advantaged Accounts", "debit",  "HSA CONTR *",             False),
    (112101, "Fidelity – RSUs (Vested)",           "Asset",       "Investments",                          "debit",  None,                      False),
    (112102, "Fidelity – RSUs (Unvested)",         "Memo Asset*", "Equity Compensation (Off-BS)",         "debit",  None,                      True),
    (120101, "Primary Residence",                  "Asset",       "Real Estate",                          "debit",  None,                      False),
    (200101, "EJ Mastercard",                      "Liability",   "Credit Cards",                         "credit", None,                      False),
    (210101, "Loan Payable – Parents",             "Liability",   "Long-Term Debt",                       "credit", None,                      False),
    (210102, "Mortgage Payable",                   "Liability",   "Long-Term Debt",                       "credit", None,                      False),
    (300101, "Owner's Equity",                     "Equity",      "Contributed Capital",                  "credit", None,                      False),
    (300102, "Prior Period Net Worth",             "Equity",      "Retained Equity",                      "credit", None,                      False),
    (300103, "Current Period Net Income",          "Equity",      "Earnings",                             "credit", None,                      False),
    (400101, "Salary – Regular Earnings",          "Income",      "Earned Income",                        "credit", "REGULAR EARNING",         False),
    (400102, "Management Incentive / Bonus",       "Income",      "Variable Compensation",                "credit", "MGMT INCENTIVE",          False),
    (400103, "Equity Compensation – RSUs",         "Income",      "Equity Compensation",                  "credit", "RS/RSU GROSS",            False),
    (400104, "Employer Stock Contribution",        "Income",      "Equity Compensation",                  "credit", "CO STK CONT",             False),
    (400106, "Employer 401(k) Match",             "Income",      "Employer Benefits",                    "credit", None,                      False),
    (410101, "Capital Gains – Realized",           "Income",      "Investment Income",                    "credit", None,                      False),
    (410102, "Capital Losses – Realized",          "Income",      "Investment Income",                    "debit",  None,                      False),
    (410103, "Unrealized Market Gain/Loss",         "Income",      "Investment Income",                    "credit", None,                      False),
    (510101, "Mortgage Interest",                  "Expense",     "Housing",                              "debit",  None,                      False),
    (510102, "Property Taxes",                     "Expense",     "Housing",                              "debit",  None,                      False),
    (510103, "Home Insurance",                     "Expense",     "Housing",                              "debit",  None,                      False),
    (510104, "Electricity",                        "Expense",     "Utilities",                            "debit",  None,                      False),
    (510105, "Natural Gas",                        "Expense",     "Utilities",                            "debit",  None,                      False),
    (510106, "Water, Sewer & Trash",               "Expense",     "Utilities",                            "debit",  None,                      False),
    (510109, "Home Repairs & Maintenance",         "Expense",     "Housing",                              "debit",  None,                      False),
    (510110, "Yard & Lawn Maintenance",            "Expense",     "Housing",                              "debit",  None,                      False),
    (520101, "Groceries",                          "Expense",     "Food",                                 "debit",  None,                      False),
    (520102, "Dining Out",                         "Expense",     "Food",                                 "debit",  None,                      False),
    (520103, "Alcohol",                            "Expense",     "Food",                                 "debit",  None,                      False),
    (520104, "Household Supplies",                 "Expense",     "Housing",                              "debit",  None,                      False),
    (530201, "Fuel",                               "Expense",     "Transportation",                       "debit",  None,                      False),
    (530202, "Auto Insurance",                     "Expense",     "Transportation",                       "debit",  None,                      False),
    (530203, "Vehicle Maintenance & Repairs",      "Expense",     "Transportation",                       "debit",  None,                      False),
    (530204, "Registration & Taxes",               "Expense",     "Transportation",                       "debit",  None,                      False),
    (530205, "Parking & Tolls",                    "Expense",     "Transportation",                       "debit",  None,                      False),
    (530206, "Car Wash",                           "Expense",     "Transportation",                       "debit",  None,                      False),
    (530207, "Ride Services (Uber, Lyft)",         "Expense",     "Transportation",                       "debit",  None,                      False),
    (540101, "Mobile Phone",                       "Expense",     "Communications",                       "debit",  None,                      False),
    (540102, "Internet",                           "Expense",     "Communications",                       "debit",  None,                      False),
    (540103, "Streaming Services",                 "Expense",     "Subscriptions",                        "debit",  None,                      False),
    (540104, "Software Subscriptions",             "Expense",     "Subscriptions",                        "debit",  None,                      False),
    (540105, "Cloud Storage",                      "Expense",     "Subscriptions",                        "debit",  None,                      False),
    (550101, "Travel",                             "Expense",     "Lifestyle",                            "debit",  None,                      False),
    (550102, "Entertainment",                      "Expense",     "Lifestyle",                            "debit",  None,                      False),
    (550103, "Hobbies & Recreation",               "Expense",     "Lifestyle",                            "debit",  None,                      False),
    (550104, "Clothing",                           "Expense",     "Personal",                             "debit",  None,                      False),
    (550105, "Grooming & Haircuts",                "Expense",     "Personal",                             "debit",  None,                      False),
    (550106, "Personal Care",                      "Expense",     "Personal",                             "debit",  None,                      False),
    (550107, "Electronics & Technology",           "Expense",     "Lifestyle",                            "debit",  None,                      False),
    (560102, "Charitable Contributions – Payroll", "Expense",     "Giving",                               "debit",  "ACNT",                    False),
    (570101, "Federal Income Tax",                 "Expense",     "Payroll Taxes",                        "debit",  "FEDERAL TAX",             False),
    (570102, "State Income Tax – Arkansas",        "Expense",     "Payroll Taxes",                        "debit",  "ARKANSAS",                False),
    (570103, "FICA – Social Security",             "Expense",     "Payroll Taxes",                        "debit",  "SOCIAL SECURITY",         False),
    (570104, "FICA – Medicare",                    "Expense",     "Payroll Taxes",                        "debit",  "MEDICARE",                False),
    (580101, "Health Insurance – Medical",         "Expense",     "Employee Benefits",                    "debit",  "INS MED U *",             False),
    (580102, "Health Insurance – Dental",          "Expense",     "Employee Benefits",                    "debit",  "INS DEN U *",             False),
    (580103, "Health Insurance – Vision",          "Expense",     "Employee Benefits",                    "debit",  "INS VIS *",               False),
    (580104, "Health Club / Wellness",             "Expense",     "Employee Benefits",                    "debit",  "HEALTH CLUB",             False),
    (999999, "Suspense",                           "Expense",     "Suspense",                             "debit",  None,                      False),
]
# fmt: on


async def seed_accounts(session: AsyncSession) -> int:
    """Add every account whose code isn't in the table yet. Returns how many were added."""
    existing = set((await session.scalars(select(Account.account_code))).all())
    rows = [
        Account(
            account_code=code,
            account_name=name,
            account_type=acct_type,
            sub_category=sub_cat,
            normal_balance=normal_bal,
            paystub_mapping=paystub,
            is_memo=is_memo,
        )
        for code, name, acct_type, sub_cat, normal_bal, paystub, is_memo in ACCOUNTS
        if code not in existing
    ]
    session.add_all(rows)
    await session.commit()
    return len(rows)


async def main() -> None:
    from app.databases.session import SessionLocal, engine

    async with SessionLocal() as session:
        added = await seed_accounts(session)
    await engine.dispose()
    print(f"added {added} accounts ({len(ACCOUNTS) - added} already there)")


if __name__ == "__main__":
    asyncio.run(main())
