from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.admin.models import (
    AuditLog,
    Employee,
    EmployeeRefreshToken,
    EmployeeSession,
)


async def get_employee_by_email(
    session: AsyncSession,
    email: str,
) -> Employee | None:
    stmt = select(Employee).where(Employee.email == email)
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_employee_by_id(
    session: AsyncSession,
    employee_id: UUID,
) -> Employee | None:
    return await session.get(Employee, employee_id)


def add_employee(session: AsyncSession, employee: Employee) -> None:
    session.add(employee)


def add_employee_session(
    session: AsyncSession,
    employee_session: EmployeeSession,
) -> None:
    session.add(employee_session)


def add_employee_refresh_token(
    session: AsyncSession,
    refresh_token: EmployeeRefreshToken,
) -> None:
    session.add(refresh_token)


async def get_employee_refresh_token_for_update(
    session: AsyncSession,
    token_hash: str,
) -> EmployeeRefreshToken | None:
    stmt = (
        select(EmployeeRefreshToken)
        .where(EmployeeRefreshToken.token_hash == token_hash)
        .with_for_update()
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_employee_session(
    session: AsyncSession,
    session_id: UUID,
) -> EmployeeSession | None:
    return await session.get(EmployeeSession, session_id)


async def revoke_employee_session(
    session: AsyncSession,
    session_id: UUID,
    revoked_at: datetime,
) -> None:
    employee_session = await get_employee_session(session, session_id)
    if employee_session is not None:
        employee_session.revoked_at = revoked_at
        employee_session.last_used_at = revoked_at


async def list_employees(
    session: AsyncSession,
) -> list[Employee]:
    stmt = select(Employee).order_by(Employee.email.asc())
    result = await session.execute(stmt)
    return list(result.scalars().all())


def add_audit_log(session: AsyncSession, audit_log: AuditLog) -> None:
    session.add(audit_log)
