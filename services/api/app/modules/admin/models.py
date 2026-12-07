"""Таблицы SQLAlchemy."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.core.models import IdMixin, TimestampMixin, enum_column


class EmployeeRole(StrEnum):
    CONTENT_MANAGER = "content_manager"
    LOYALTY_ADMIN = "loyalty_admin"
    SUPER_ADMIN = "super_admin"


class EmployeeStatus(StrEnum):
    ACTIVE = "active"
    BLOCKED = "blocked"
    DELETED = "deleted"


class Employee(IdMixin, TimestampMixin, Base):
    __tablename__ = "employees"

    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[EmployeeRole] = mapped_column(
        enum_column(EmployeeRole),
        default=EmployeeRole.CONTENT_MANAGER,
    )
    status: Mapped[EmployeeStatus] = mapped_column(
        enum_column(EmployeeStatus),
        default=EmployeeStatus.ACTIVE,
    )
    failed_attempts: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
    )
    blocked_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )


class EmployeeSession(IdMixin, TimestampMixin, Base):
    __tablename__ = "employee_sessions"
    __table_args__ = (
        Index(
            "ix_employee_sessions_employee_id_client_id",
            "employee_id",
            "client_id",
        ),
    )

    employee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("employees.id"),
    )
    client_id: Mapped[str] = mapped_column(String(100))
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_used_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )


class EmployeeRefreshToken(IdMixin, Base):
    __tablename__ = "employee_refresh_tokens"

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("employees.id"),
        index=True,
    )
    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("employee_sessions.id"),
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(
        String(64),
        unique=True,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )


class AuditLog(IdMixin, Base):
    __tablename__ = "audit_logs"

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    actor_employee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("employees.id"),
        index=True,
    )
    action: Mapped[str] = mapped_column(String(100))
    entity_type: Mapped[str] = mapped_column(String(100))
    entity_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    before_data: Mapped[dict[str, Any] | None] = mapped_column(
        JSON,
        nullable=True,
    )
    after_data: Mapped[dict[str, Any] | None] = mapped_column(
        JSON,
        nullable=True,
    )
