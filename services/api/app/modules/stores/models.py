from enum import StrEnum

from sqlalchemy import Column, ForeignKey, String, Table, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.core.models import IdMixin, TimestampMixin, enum_column

promotion_stores = Table(
    "promotion_stores",
    Base.metadata,
    Column(
        "promotion_id",
        Uuid(as_uuid=True),
        ForeignKey("promotions.id"),
        primary_key=True,
    ),
    Column(
        "store_id",
        Uuid(as_uuid=True),
        ForeignKey("stores.id"),
        primary_key=True,
    ),
)

event_stores = Table(
    "event_stores",
    Base.metadata,
    Column(
        "event_id",
        Uuid(as_uuid=True),
        ForeignKey("events.id"),
        primary_key=True,
    ),
    Column(
        "store_id",
        Uuid(as_uuid=True),
        ForeignKey("stores.id"),
        primary_key=True,
    ),
)


class StoreStatus(StrEnum):
    ACTIVE = "active"
    CLOSED = "closed"


class Store(IdMixin, TimestampMixin, Base):
    __tablename__ = "stores"

    name: Mapped[str] = mapped_column(String(255))
    city: Mapped[str] = mapped_column(String(100))
    address: Mapped[str] = mapped_column(String(500))

    status: Mapped[StoreStatus] = mapped_column(
        enum_column(StoreStatus),
        default=StoreStatus.ACTIVE,
    )

    api_key: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        index=True,
    )
    api_secret_encrypted: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )
