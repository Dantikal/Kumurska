from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.errors import ApiError
from app.core.redis import get_redis
from app.modules.pos.dependencies import get_authenticated_store
from app.modules.pos.schemas import (
    POSCancelRequest,
    POSClientRead,
    POSConfirmRead,
    POSConfirmRequest,
    POSIdentifyRequest,
    POSQuoteRead,
    POSQuoteRequest,
    POSRefundRead,
    POSRefundRequest,
)
from app.modules.pos.service import (
    cancel_quote,
    confirm_quote,
    create_quote,
    identify_client_by_qr,
)
from app.modules.purchases import service as purchases_service
from app.modules.stores.models import Store

router = APIRouter(prefix="/pos", tags=["pos"])


@router.post("/identify", response_model=POSClientRead)
async def identify_pos_client(
    payload: POSIdentifyRequest,
    _store: Store = Depends(get_authenticated_store),
    session: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> POSClientRead:
    """Идентифицировать клиента по одноразовому QR-коду."""
    return await identify_client_by_qr(session, redis, payload.qr_token)


@router.post("/quote", response_model=POSQuoteRead)
async def create_pos_quote(
    payload: POSQuoteRequest,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
    store: Store = Depends(get_authenticated_store),
    session: AsyncSession = Depends(get_db),
) -> POSQuoteRead:
    """Создать котировку и зарезервировать баллы."""
    try:
        quote = await create_quote(
            session,
            store.id,
            payload,
            str(idempotency_key),
        )
        await session.commit()
        return quote
    except Exception:
        await session.rollback()
        raise


@router.post("/cancel", status_code=204)
async def cancel_pos_quote(
    payload: POSCancelRequest,
    store: Store = Depends(get_authenticated_store),
    session: AsyncSession = Depends(get_db),
) -> None:
    """Отменить котировку и освободить зарезервированные баллы."""
    try:
        expired = await cancel_quote(session, store.id, payload)
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    if expired:
        raise ApiError(
            409,
            "QUOTE_EXPIRED",
            "Срок действия котировки истёк",
        )


@router.post("/confirm", response_model=POSConfirmRead)
async def confirm_pos_purchase(
    payload: POSConfirmRequest,
    store: Store = Depends(get_authenticated_store),
    session: AsyncSession = Depends(get_db),
) -> POSConfirmRead:
    """Подтвердить покупку по ранее созданной котировке."""
    try:
        purchase = await confirm_quote(session, store.id, payload)

        if purchase is None:
            await session.commit()
            expired = True
        else:
            purchase_read = await purchases_service.get_purchase_details(
                session,
                purchase.id,
                purchase.user_id,
            )
            await session.commit()
            expired = False

    except Exception:
        await session.rollback()
        raise

    if expired:
        raise ApiError(
            409,
            "RESERVATION_EXPIRED",
            "Срок действия котировки или резерва истёк. Создайте новую котировку.",
        )

    return POSConfirmRead(
        quote_id=payload.quote_id,
        purchase_id=purchase.id,
        external_id=payload.external_id,
        status=purchase.status.value,
        total_amount=purchase.total_amount,
        paid_amount=purchase.paid_amount,
        points_redeemed=purchase_read.points_redeemed,
        cashback_earned=purchase_read.cashback_earned,
    )


@router.post("/refund", response_model=POSRefundRead)
async def refund_pos_purchase(
    payload: POSRefundRequest,
    store: Store = Depends(get_authenticated_store),
    session: AsyncSession = Depends(get_db),
) -> POSRefundRead:
    """Оформить полный или частичный возврат покупки."""
    try:
        purchase, refund, total_refunded = await purchases_service.refund_purchase(
            session=session,
            store_id=store.id,
            refund_external_id=payload.refund_external_id,
            amount=payload.amount,
            purchase_id=payload.purchase_id,
            original_external_id=payload.original_external_id,
            reason=payload.reason,
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    return POSRefundRead(
        refund_id=refund.id,
        purchase_id=purchase.id,
        refund_external_id=refund.external_id,
        amount=refund.amount,
        total_refunded=total_refunded,
        purchase_status=purchase.status.value,
    )
