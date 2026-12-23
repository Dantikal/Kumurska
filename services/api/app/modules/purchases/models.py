# app/modules/purchases/models.py
import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.core.models import IdMixin, TimestampMixin, enum_column


class PurchaseStatus(StrEnum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    REFUNDED = "refunded"
    CANCELLED = "cancelled"


class PurchaseEventStatus(StrEnum):
    CALCULATED = "calculated"
    RESERVED = "reserved"
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    REFUNDED = "refunded"


class PurchaseEventActorType(StrEnum):
    STORE = "store"
    SYSTEM = "system"
    ONE_C = "1c"


class PurchaseQuoteStatus(StrEnum):
    CALCULATED = "calculated"
    RESERVED = "reserved"
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class PurchaseQuote(IdMixin, TimestampMixin, Base):
    __tablename__ = "purchase_quotes"
    __table_args__ = (
        UniqueConstraint(
            "store_id",
            "source",
            "idempotency_key",
            name="uq_purchase_quotes_store_source_idempotency",
        ),
        UniqueConstraint(
            "source",
            "external_id",
            name="uq_purchase_quotes_source_external_id",
        ),
        CheckConstraint(
            "points_to_redeem >= 0",
            name="purchase_quote_points_non_negative",
        ),
    )

    store_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("stores.id"),
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id"),
        index=True,
    )
    source: Mapped[str] = mapped_column(String(50))
    external_id: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )
    idempotency_key: Mapped[str] = mapped_column(String(100))
    request_hash: Mapped[bytes] = mapped_column(LargeBinary(32))
    receipt_number: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    paid_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    points_to_redeem: Mapped[int] = mapped_column(Integer, default=0)
    purchased_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[PurchaseQuoteStatus] = mapped_column(
        enum_column(PurchaseQuoteStatus),
        default=PurchaseQuoteStatus.CALCULATED,
    )


class PurchaseQuoteItem(IdMixin, TimestampMixin, Base):
    __tablename__ = "purchase_quote_items"

    quote_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("purchase_quotes.id"),
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255))
    quantity: Mapped[int] = mapped_column(Integer)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    line_total: Mapped[Decimal] = mapped_column(Numeric(12, 2))


class Purchase(IdMixin, TimestampMixin, Base):
    __tablename__ = "purchases"
    __table_args__ = (
        UniqueConstraint("source", "external_id", name="uq_purchases_source_external_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("stores.id"),
        nullable=True,
        index=True,
    )
    source: Mapped[str] = mapped_column(String(50))
    external_id: Mapped[str] = mapped_column(String(100))
    request_hash: Mapped[bytes | None] = mapped_column(
        LargeBinary(32),
        nullable=True,
    )
    receipt_number: Mapped[str | None] = mapped_column(String(100), nullable=True)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    paid_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    points_to_redeem: Mapped[int] = mapped_column(Integer, default=0)
    purchased_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[PurchaseStatus] = mapped_column(
        enum_column(PurchaseStatus), default=PurchaseStatus.PENDING
    )


class PurchaseItem(IdMixin, TimestampMixin, Base):
    __tablename__ = "purchase_items"

    purchase_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("purchases.id"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    quantity: Mapped[int] = mapped_column(Integer)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    line_total: Mapped[Decimal] = mapped_column(Numeric(12, 2))


class PurchaseRefund(IdMixin, Base):
    __tablename__ = "purchase_refunds"
    __table_args__ = (
        UniqueConstraint(
            "purchase_id",
            "external_id",
            name="uq_purchase_refunds_purchase_external_id",
        ),
        CheckConstraint(
            "amount > 0",
            name="purchase_refund_amount_positive",
        ),
    )

    purchase_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("purchases.id"),
        index=True,
    )
    external_id: Mapped[str] = mapped_column(String(100))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )


class PurchaseEvent(Base):
    __tablename__ = "purchase_events"
    __table_args__ = (
        CheckConstraint(
            "purchase_id IS NOT NULL OR quote_id IS NOT NULL",
            name="purchase_event_reference_required",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    purchase_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("purchases.id"),
        nullable=True,
        index=True,
    )
    quote_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("purchase_quotes.id"),
        nullable=True,
        index=True,
    )
    status: Mapped[PurchaseEventStatus] = mapped_column(
        enum_column(PurchaseEventStatus),
    )
    actor_type: Mapped[PurchaseEventActorType] = mapped_column(
        enum_column(PurchaseEventActorType),
    )
    actor_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
