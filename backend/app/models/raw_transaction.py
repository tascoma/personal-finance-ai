import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    func,
    or_,
)
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class RawTransaction(Base):
    __tablename__ = "raw_transactions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('staged', 'approved', 'rejected', 'posted')",
            name="ck_raw_txn_status",
        ),
        Index("ix_raw_txn_period_id", "period_id"),
        Index("ix_raw_txn_dedup_hash", "dedup_hash"),
        Index("ix_raw_txn_flagged", "is_flagged", postgresql_where="is_flagged = TRUE"),
    )

    raw_txn_id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("documents.document_id"), nullable=False
    )
    period_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("periods.period_id"), nullable=False
    )
    txn_date: Mapped[date] = mapped_column(Date, nullable=False)
    description: Mapped[str] = mapped_column(String, nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(15, 2), nullable=False)
    suggested_account_code: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("accounts.account_code"), nullable=True
    )
    classifier_confidence: Mapped[Decimal | None] = mapped_column(
        Numeric(4, 3), nullable=True
    )
    # What the classifier (or history match) first suggested, kept when a person
    # re-categorises the row, so the AI's accuracy can be read from posted rows.
    ai_account_code: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("accounts.account_code"), nullable=True
    )
    ai_confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3), nullable=True)
    ai_model: Mapped[str | None] = mapped_column(String, nullable=True)
    is_flagged: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_duplicate: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    dedup_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    # A bank row that is the second copy of money another document already books: a paystub's
    # net pay, a mortgage payment, a card payment (app/services/transfers.py). Posting skips it.
    # If the row it matched is deleted (a reparse), it's free again and matched anew.
    matched_txn_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("raw_transactions.raw_txn_id", ondelete="SET NULL"), nullable=True
    )
    # Unmatched by hand: never matched again.
    match_declined: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    status: Mapped[str] = mapped_column(String, default="staged", nullable=False)
    journal_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("journal_entries.entry_id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )

    @hybrid_property
    def is_copy(self) -> bool:
        """Booked elsewhere: an exact repeat, or a bank row matched to another document's row."""
        return self.is_duplicate or self.matched_txn_id is not None

    @is_copy.inplace.expression
    @classmethod
    def _is_copy_expression(cls):
        return or_(cls.is_duplicate, cls.matched_txn_id.is_not(None))
