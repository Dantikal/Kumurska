import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.modules.admin import repository
from app.modules.admin.models import Employee, EmployeeRefreshToken, EmployeeSession
from app.modules.auth.tokens import TokenPair, hash_refresh_token

JWT_ALGORITHM = "HS256"
EMPLOYEE_ACCESS_TOKEN_TYPE = "employee_access"


class InvalidEmployeeTokenError(Exception):
    pass


@dataclass(frozen=True)
class EmployeeAccessClaims:
    employee_id: uuid.UUID
    session_id: uuid.UUID
    role: str


def create_employee_access_token(
    employee: Employee,
    employee_session: EmployeeSession,
    now: datetime | None = None,
) -> str:
    now = now or datetime.now(UTC)
    payload = {
        "sub": str(employee.id),
        "sid": str(employee_session.id),
        "type": EMPLOYEE_ACCESS_TOKEN_TYPE,
        "role": employee.role.value,
        "iat": now,
        "exp": now + timedelta(minutes=settings.access_token_ttl_minutes),
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=JWT_ALGORITHM)


def decode_employee_access_token(token: str) -> EmployeeAccessClaims:
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[JWT_ALGORITHM],
            options={"require": ["sub", "sid", "type", "role", "exp"]},
        )
        if payload["type"] != EMPLOYEE_ACCESS_TOKEN_TYPE:
            raise InvalidEmployeeTokenError

        return EmployeeAccessClaims(
            employee_id=uuid.UUID(payload["sub"]),
            session_id=uuid.UUID(payload["sid"]),
            role=payload["role"],
        )
    except (jwt.PyJWTError, ValueError, TypeError, KeyError) as exc:
        raise InvalidEmployeeTokenError from exc


async def issue_employee_session_tokens(
    session: AsyncSession,
    employee: Employee,
    employee_session: EmployeeSession,
    now: datetime,
) -> TokenPair:
    refresh_token = uuid.uuid4().hex + uuid.uuid4().hex

    repository.add_employee_refresh_token(
        session,
        EmployeeRefreshToken(
            employee_id=employee.id,
            session_id=employee_session.id,
            token_hash=hash_refresh_token(refresh_token),
            expires_at=now + timedelta(days=settings.refresh_token_ttl_days),
        ),
    )

    return TokenPair(
        access_token=create_employee_access_token(employee, employee_session, now),
        refresh_token=refresh_token,
        expires_in=settings.access_token_ttl_minutes * 60,
    )
