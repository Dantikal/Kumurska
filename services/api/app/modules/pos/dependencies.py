import hashlib
import hmac
import time
from typing import Annotated

from cryptography.fernet import InvalidToken
from fastapi import Depends, Header, Request
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.errors import ApiError
from app.core.redis import get_redis
from app.modules.stores import repository as stores_repository
from app.modules.stores.models import Store, StoreStatus
from app.modules.stores.security import decrypt_api_secret


def _invalid_pos_auth() -> ApiError:
    return ApiError(
        401,
        "INVALID_POS_AUTH",
        "Недействительные учётные данные POS",
    )


async def get_authenticated_store(
    request: Request,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    api_key: Annotated[str | None, Header(alias="X-Api-Key")] = None,
    timestamp: Annotated[str | None, Header(alias="X-Timestamp")] = None,
    nonce: Annotated[str | None, Header(alias="X-Nonce")] = None,
    signature: Annotated[str | None, Header(alias="X-Signature")] = None,
) -> Store:
    """Проверяет API key, временную метку, HMAC-подпись и уникальность nonce."""
    if not all((api_key, timestamp, nonce, signature)):
        raise _invalid_pos_auth()

    if len(api_key) > 64 or not 1 <= len(nonce) <= 128:
        raise _invalid_pos_auth()

    if not timestamp.isascii() or not timestamp.isdigit() or len(timestamp) > 12:
        raise _invalid_pos_auth()

    request_timestamp = int(timestamp)

    if abs(time.time() - request_timestamp) > 300:
        raise _invalid_pos_auth()

    store = await stores_repository.get_store_by_api_key(db, api_key)

    if store is not None:
        request.state.pos_store_id = store.id

    if store is None or store.status != StoreStatus.ACTIVE:
        raise _invalid_pos_auth()

    if not store.api_secret_encrypted:
        raise _invalid_pos_auth()

    try:
        secret = decrypt_api_secret(store.api_secret_encrypted)
    except (InvalidToken, ValueError, TypeError):
        raise _invalid_pos_auth() from None

    try:
        raw_path = request.scope.get("raw_path")
        if raw_path is None:
            raw_path = request.url.path.encode("ascii")

        path = raw_path.decode("ascii")
        query_string = request.scope.get("query_string", b"")

        if query_string:
            path = f"{path}?{query_string.decode('ascii')}"
    except UnicodeError:
        raise _invalid_pos_auth() from None

    body = await request.body()
    body_hash = hashlib.sha256(body).hexdigest()

    canonical_string = f"{request.method.upper()}\n{path}\n{timestamp}\n{nonce}\n{body_hash}"

    expected_signature = hmac.new(
        secret.encode("utf-8"),
        canonical_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    if (
        len(signature) != 64
        or not signature.isascii()
        or not hmac.compare_digest(expected_signature, signature)
    ):
        raise _invalid_pos_auth()

    nonce_key = f"pos:nonce:{store.id}:{nonce}"

    try:
        nonce_saved = await redis.set(
            nonce_key,
            "1",
            nx=True,
            ex=600,
        )
    except RedisError as exc:
        raise ApiError(
            503,
            "POS_SERVICE_UNAVAILABLE",
            "Временно недоступен сервис проверки POS-запросов",
        ) from exc

    if not nonce_saved:
        raise _invalid_pos_auth()

    return store
