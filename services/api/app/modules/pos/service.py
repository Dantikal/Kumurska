import uuid

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.modules.loyalty import repository as loyalty_repository
from app.modules.loyalty.qr import consume_qr_token, verify_qr_token
from app.modules.pos.schemas import POSClientRead


def mask_name(name: str | None) -> str:
    if not name or not name.strip():
        return "Клиент"

    parts = name.split()

    if len(parts) == 1:
        return parts[0]

    return f"{parts[0]} {parts[1][0].upper()}."


async def identify_client(
    session: AsyncSession,
    account_id: uuid.UUID,
) -> POSClientRead:
    row = await loyalty_repository.get_account_for_pos(session, account_id)

    if row is None:
        raise ApiError(
            404,
            "CLIENT_NOT_FOUND",
            "Клиент не найден",
        )

    account, level, user = row

    return POSClientRead(
        client_id=account.id,
        masked_name=mask_name(user.name),
        loyalty_level=level.name,
        cashback_percent=level.cashback_percent,
        balance=account.balance,
        redeemable_points=account.balance,
    )


async def identify_client_by_qr(
    session: AsyncSession,
    redis: Redis,
    token: str,
) -> POSClientRead:
    try:
        claims = verify_qr_token(token)
    except ValueError as exc:
        raise ApiError(
            401,
            "INVALID_QR",
            "QR-код недействителен или срок его действия истёк",
        ) from exc

    try:
        consumed = await consume_qr_token(redis, claims)
    except RedisError as exc:
        raise ApiError(
            503,
            "POS_SERVICE_UNAVAILABLE",
            "Временно недоступен сервис проверки POS-запросов",
        ) from exc

    if not consumed:
        raise ApiError(
            409,
            "QR_ALREADY_USED",
            "QR-код уже использован или срок его действия истёк",
        )

    return await identify_client(session, claims.account_id)
