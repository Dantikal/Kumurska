"""Бизнес-логика и транзакции."""

import secrets
import uuid
from datetime import UTC, datetime, timedelta

from anyio import to_thread
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ApiError
from app.core.passwords import hash_password, verify_password
from app.modules.admin import repository
from app.modules.admin.models import (
    AuditLog,
    Employee,
    EmployeeSession,
    EmployeeStatus,
)
from app.modules.admin.schemas import (
    EmployeeCreateRequest,
    EmployeeRead,
    EmployeeRoleUpdate,
)
from app.modules.admin.tokens import issue_employee_session_tokens
from app.modules.auth.schemas import TokenResponse
from app.modules.auth.tokens import hash_refresh_token

_dummy_employee_password_hash = hash_password(secrets.token_urlsafe(16))


def _invalid_credentials() -> ApiError:
    return ApiError(
        401,
        "INVALID_EMPLOYEE_CREDENTIALS",
        "Неверный email или пароль",
    )


def _employee_blocked() -> ApiError:
    return ApiError(
        403,
        "EMPLOYEE_BLOCKED",
        "Учётная запись сотрудника временно заблокирована",
    )


def _session_expired() -> ApiError:
    return ApiError(
        401,
        "SESSION_EXPIRED",
        "Сессия завершена, войдите заново",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def login(
    session: AsyncSession,
    email: str,
    password: str,
    client_id: str,
) -> TokenResponse:
    employee = await repository.get_employee_by_email(session, email)
    password_hash = (
        employee.password_hash if employee is not None else _dummy_employee_password_hash
    )

    matches = await to_thread.run_sync(
        verify_password,
        password_hash,
        password,
    )

    now = datetime.now(UTC)

    if employee is None or not matches:
        if employee is not None and employee.status == EmployeeStatus.ACTIVE:
            employee.failed_attempts += 1

            if employee.failed_attempts >= settings.employee_max_failed_attempts:
                employee.status = EmployeeStatus.BLOCKED
                employee.blocked_until = now + timedelta(
                    minutes=settings.employee_block_minutes,
                )

            await session.commit()

        raise _invalid_credentials()

    if employee.status == EmployeeStatus.DELETED:
        raise _invalid_credentials()

    if employee.status == EmployeeStatus.BLOCKED:
        if employee.blocked_until is None or now < employee.blocked_until:
            raise _employee_blocked()

        employee.status = EmployeeStatus.ACTIVE
        employee.failed_attempts = 0
        employee.blocked_until = None

    employee.failed_attempts = 0
    employee.blocked_until = None

    employee_session = EmployeeSession(
        employee_id=employee.id,
        client_id=client_id,
        last_used_at=now,
    )
    repository.add_employee_session(session, employee_session)
    await session.flush()

    tokens = await issue_employee_session_tokens(
        session,
        employee,
        employee_session,
        now,
    )
    await session.commit()

    return TokenResponse(
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        expires_in=tokens.expires_in,
    )


async def refresh(
    session: AsyncSession,
    refresh_token: str,
    client_id: str,
) -> TokenResponse:
    token = await repository.get_employee_refresh_token_for_update(
        session,
        hash_refresh_token(refresh_token),
    )

    if token is None:
        raise _session_expired()

    employee_session = await repository.get_employee_session(
        session,
        token.session_id,
    )
    employee = await repository.get_employee_by_id(
        session,
        token.employee_id,
    )

    if (
        employee_session is None
        or employee_session.employee_id != token.employee_id
        or employee_session.revoked_at is not None
    ):
        raise _session_expired()

    now = datetime.now(UTC)

    if token.used_at is not None:
        await repository.revoke_employee_session(
            session,
            employee_session.id,
            now,
        )
        await session.commit()
        raise _session_expired()

    if now >= token.expires_at or employee_session.client_id != client_id:
        raise _session_expired()

    if employee is None or employee.status in (
        EmployeeStatus.BLOCKED,
        EmployeeStatus.DELETED,
    ):
        raise _employee_blocked()

    token.used_at = now
    employee_session.last_used_at = now

    tokens = await issue_employee_session_tokens(
        session,
        employee,
        employee_session,
        now,
    )
    await session.commit()

    return TokenResponse(
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        expires_in=tokens.expires_in,
    )


async def logout(
    session: AsyncSession,
    employee_id: uuid.UUID,
    session_id: uuid.UUID,
) -> None:
    employee_session = await repository.get_employee_session(
        session,
        session_id,
    )

    if employee_session is None or employee_session.employee_id != employee_id:
        return

    await repository.revoke_employee_session(
        session,
        session_id,
        datetime.now(UTC),
    )
    await session.commit()


async def list_employees(
    session: AsyncSession,
) -> list[EmployeeRead]:
    employees = await repository.list_employees(session)
    return [EmployeeRead.model_validate(employee) for employee in employees]


async def create_employee(
    session: AsyncSession,
    actor_employee_id: uuid.UUID,
    data: EmployeeCreateRequest,
) -> EmployeeRead:
    existing_employee = await repository.get_employee_by_email(session, data.email)
    if existing_employee is not None:
        raise ApiError(
            409,
            "EMPLOYEE_EMAIL_EXISTS",
            "Сотрудник с таким email уже существует",
        )

    password_hash = await to_thread.run_sync(hash_password, data.password)
    employee = Employee(
        email=data.email,
        password_hash=password_hash,
        role=data.role,
    )
    repository.add_employee(session, employee)
    await session.flush()

    repository.add_audit_log(
        session,
        AuditLog(
            actor_employee_id=actor_employee_id,
            action="employee.create",
            entity_type="employee",
            entity_id=employee.id,
            before_data=None,
            after_data={
                "email": employee.email,
                "role": employee.role.value,
                "status": employee.status.value,
            },
        ),
    )

    await session.commit()
    return EmployeeRead.model_validate(employee)


async def update_employee_role(
    session: AsyncSession,
    actor_employee_id: uuid.UUID,
    employee_id: uuid.UUID,
    data: EmployeeRoleUpdate,
) -> EmployeeRead:
    employee = await repository.get_employee_by_id(session, employee_id)
    if employee is None:
        raise ApiError(
            404,
            "EMPLOYEE_NOT_FOUND",
            "Сотрудник не найден",
        )

    old_role = employee.role.value
    employee.role = data.role
    await session.flush()

    repository.add_audit_log(
        session,
        AuditLog(
            actor_employee_id=actor_employee_id,
            action="employee.role.update",
            entity_type="employee",
            entity_id=employee.id,
            before_data={"role": old_role},
            after_data={"role": employee.role.value},
        ),
    )

    await session.commit()
    return EmployeeRead.model_validate(employee)
