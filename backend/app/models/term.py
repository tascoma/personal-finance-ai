import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Term(Base):
    """A private name or number, redacted from every prompt (see `app.services.scrub`).

    The second line of defence behind the scrubber's own rules: names and numbers
    the rules can't find, added by the user, plus values the rules found once and
    should catch everywhere (`source='detected'`). Numbers are stored as digits
    only. Card numbers are never stored.

    `kind='alias'` rows aren't redacted: the name (an institution, the employer)
    is swapped for `alias` in everything a model sees (`app.services.mask`).
    """

    __tablename__ = "terms"
    __table_args__ = (
        CheckConstraint("kind IN ('name', 'number', 'alias')", name="ck_terms_kind"),
        CheckConstraint("(kind = 'alias') = (alias IS NOT NULL)", name="ck_terms_alias"),
        CheckConstraint("source IN ('user', 'detected')", name="ck_terms_source"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()")
    )
    term: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    alias: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
