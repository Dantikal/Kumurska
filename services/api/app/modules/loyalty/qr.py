import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt
from redis.asyncio import Redis

from app.core.config import settings

QR_ALGORITHM = "HS256"
QR_TOKEN_TYPE = "loyalty_qr"


def create_qr_token(account_id: uuid.UUID) -> str:
    now = datetime.now(UTC)

    payload = {
        "sub": str(account_id),
        "type": QR_TOKEN_TYPE,
        "iat": now,
        "exp": now + timedelta(seconds=settings.qr_ttl_seconds),
        "jti": uuid.uuid4().hex,
    }

    return jwt.encode(payload, settings.qr_secret, algorithm=QR_ALGORITHM)


@dataclass(frozen=True)
class QRClaims:
    account_id: uuid.UUID
    token_id: str
    expires_at: int


def verify_qr_token(token: str) -> QRClaims:
    try:
        payload = jwt.decode(
            token,
            settings.qr_secret,
            algorithms=[QR_ALGORITHM],
            options={"require": ["sub", "type", "exp", "iat", "jti"]},
        )

        if payload["type"] != QR_TOKEN_TYPE:
            raise ValueError("Invalid QR token type")

        account_id = uuid.UUID(payload["sub"])

        token_id = payload["jti"]
        if not isinstance(token_id, str):
            raise ValueError("Invalid QR token ID")

        uuid.UUID(token_id)

        expires_at = payload["exp"]
        if isinstance(expires_at, bool) or not isinstance(expires_at, int):
            raise ValueError("Invalid QR expiration")

        return QRClaims(
            account_id=account_id,
            token_id=token_id,
            expires_at=expires_at,
        )
    except (jwt.PyJWTError, ValueError, TypeError, KeyError) as exc:
        raise ValueError("Invalid or expired QR token") from exc


def get_qr_remaining_ttl(claims: QRClaims) -> int:
    remaining = claims.expires_at - int(datetime.now(UTC).timestamp())
    return max(remaining, 0)


async def consume_qr_token(redis: Redis, claims: QRClaims) -> bool:
    ttl = get_qr_remaining_ttl(claims)

    if ttl <= 0:
        return False

    result = await redis.set(
        f"qr:used:{claims.token_id}",
        "1",
        ex=ttl,
        nx=True,
    )

    return result is True or result == "OK"
