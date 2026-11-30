from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.errors import ApiError
from app.modules.admin.models import Employee, EmployeeSession, EmployeeStatus
from app.modules.admin.tokens import (
    EmployeeAccessClaims,
    InvalidEmployeeTokenError,
    decode_employee_access_token,
)

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Staff:
    id: UUID
    roles: frozenset[str]


async def get_employee_claims(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> EmployeeAccessClaims:
    if credentials is None:
        raise ApiError(
            401,
            "NOT_AUTHENTICATED",
            "Требуется авторизация",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        return decode_employee_access_token(credentials.credentials)
    except InvalidEmployeeTokenError:
        raise ApiError(
            401,
            "INVALID_TOKEN",
            "Недействительный токен",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None


async def get_current_employee(
    claims: EmployeeAccessClaims = Depends(get_employee_claims),
    db: AsyncSession = Depends(get_db),
) -> Employee:
    employee = await db.get(Employee, claims.employee_id)
    employee_session = await db.get(EmployeeSession, claims.session_id)

    if (
        employee is None
        or employee_session is None
        or employee_session.employee_id != employee.id
        or employee_session.revoked_at is not None
        or employee.status != EmployeeStatus.ACTIVE
    ):
        raise ApiError(
            401,
            "SESSION_EXPIRED",
            "Сессия завершена, войдите заново",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return employee


async def get_current_staff(
    employee: Employee = Depends(get_current_employee),
) -> Staff:
    """Совместимый адаптер для content-admin старого API."""
    return Staff(
        id=employee.id,
        roles=frozenset({employee.role.value}),
    )


def require_role(required_role: str) -> Callable:
    async def dependency(
        staff: Staff = Depends(get_current_staff),
    ) -> Staff:
        if required_role not in staff.roles and "super_admin" not in staff.roles:
            raise ApiError(
                403,
                "FORBIDDEN",
                "Недостаточно прав",
            )

        return staff

    return dependency


require_super_admin = require_role("super_admin")
