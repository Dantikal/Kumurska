import hashlib
import json
from decimal import Decimal
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.modules.purchases import repository
from app.modules.purchases.models import (
    Purchase,
    PurchaseEvent,
    PurchaseEventActorType,
    PurchaseEventStatus,
    PurchaseItem,
    PurchaseRefund,
    PurchaseStatus,
)
from app.modules.purchases.schemas import PurchaseCreate, PurchaseRead


def calculate_purchase_request_hash(
    data: PurchaseCreate,
    store_id: UUID | None = None,
) -> bytes:
    payload = data.model_dump(mode="json")
    payload["store_id"] = str(store_id) if store_id is not None else None
    canonical_payload = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical_payload.encode("utf-8")).digest()


async def record_purchase(
    session: AsyncSession,
    data: PurchaseCreate,
    store_id: UUID | None = None,
) -> Purchase:
    request_hash = calculate_purchase_request_hash(data, store_id)

    existing_purchase = await repository.get_purchase_by_external_id(
        session,
        data.source,
        data.external_id,
    )

    if existing_purchase is not None:
        if existing_purchase.request_hash != request_hash:
            raise ApiError(
                409,
                "IDEMPOTENCY_CONFLICT",
                "Запрос с таким внешним идентификатором уже существует с другими данными",
            ) from None
        return existing_purchase

    purchase = Purchase(
        user_id=data.user_id,
        store_id=store_id,
        source=data.source,
        external_id=data.external_id,
        request_hash=request_hash,
        receipt_number=data.receipt_number,
        total_amount=data.total_amount,
        paid_amount=data.paid_amount,
        points_to_redeem=data.points_redeemed,
        purchased_at=data.purchased_at,
        status=PurchaseStatus.PENDING,
    )

    try:
        async with session.begin_nested():
            purchase = await repository.create_purchase(session, purchase)
    except IntegrityError:
        existing_purchase = await repository.get_purchase_by_external_id(
            session,
            data.source,
            data.external_id,
        )

        if existing_purchase is not None:
            if existing_purchase.request_hash != request_hash:
                raise ApiError(
                    409,
                    "IDEMPOTENCY_CONFLICT",
                    "Запрос с таким внешним идентификатором уже существует с другими данными",
                ) from None
            return existing_purchase

        raise

    items = [
        PurchaseItem(
            purchase_id=purchase.id,
            name=item.name,
            quantity=item.quantity,
            unit_price=item.unit_price,
            line_total=item.line_total,
        )
        for item in data.items
    ]

    await repository.create_purchase_items(session, items)

    return purchase


async def get_total_amounts_by_ids(
    session: AsyncSession,
    purchase_ids: list[UUID],
    user_id: UUID,
) -> dict[UUID, Decimal]:
    return await repository.get_total_amounts_by_ids(
        session,
        purchase_ids,
        user_id,
    )


async def get_purchase_details(
    session: AsyncSession,
    purchase_id: UUID,
    user_id: UUID,
) -> PurchaseRead:
    from app.modules.loyalty import service as loyalty_service

    purchase = await repository.get_purchase(
        session,
        purchase_id,
        user_id,
    )

    if purchase is None:
        raise ApiError(
            404,
            "PURCHASE_NOT_FOUND",
            "Покупка не найдена",
        )

    items = await repository.get_purchase_items(
        session,
        purchase_id,
    )

    points_redeemed, cashback_earned = await loyalty_service.get_purchase_rewards(
        session,
        purchase_id,
        user_id,
    )

    return PurchaseRead(
        id=purchase.id,
        receipt_number=purchase.receipt_number,
        total_amount=purchase.total_amount,
        paid_amount=purchase.paid_amount,
        points_redeemed=points_redeemed,
        cashback_earned=cashback_earned,
        purchased_at=purchase.purchased_at,
        status=purchase.status.value,
        items=items,
        created_at=purchase.created_at,
        updated_at=purchase.updated_at,
    )


async def confirm_purchase(
    session: AsyncSession,
    purchase_id: UUID,
    *,
    exclude_quote_id: UUID | None = None,
) -> Purchase:
    from app.modules.loyalty import service as loyalty_service

    purchase = await repository.get_purchase_for_update(
        session,
        purchase_id,
    )

    if purchase is None:
        raise ApiError(
            404,
            "PURCHASE_NOT_FOUND",
            "Покупка не найдена",
        )

    if purchase.status == PurchaseStatus.CONFIRMED:
        return purchase

    if purchase.status != PurchaseStatus.PENDING:
        raise ApiError(
            400,
            "PURCHASE_CANNOT_BE_CONFIRMED",
            "Эту покупку нельзя подтвердить",
        )

    await loyalty_service.apply_purchase_rewards(
        session=session,
        purchase_id=purchase.id,
        user_id=purchase.user_id,
        paid_amount=purchase.paid_amount,
        points_to_redeem=purchase.points_to_redeem,
        purchased_at=purchase.purchased_at,
        exclude_quote_id=exclude_quote_id,
    )

    purchase.status = PurchaseStatus.CONFIRMED

    await session.flush()

    return purchase


async def refund_purchase(
    session: AsyncSession,
    store_id: UUID,
    refund_external_id: str,
    amount: Decimal,
    *,
    purchase_id: UUID | None = None,
    original_external_id: str | None = None,
    reason: str | None = None,
) -> tuple[Purchase, PurchaseRefund, Decimal]:
    from app.modules.loyalty import service as loyalty_service

    if purchase_id is not None:
        purchase = await repository.get_purchase_for_update(
            session,
            purchase_id,
        )
    else:
        purchase = await repository.get_purchase_for_update_by_external_id(
            session,
            "pos",
            original_external_id,
            store_id,
        )

    if purchase is None or purchase.store_id != store_id or purchase.source != "pos":
        raise ApiError(
            404,
            "PURCHASE_NOT_FOUND",
            "Покупка не найдена",
        )

    existing_refund = await repository.get_refund_by_external_id(
        session,
        purchase.id,
        refund_external_id,
    )

    if existing_refund is not None:
        if existing_refund.amount != amount:
            raise ApiError(
                409,
                "IDEMPOTENCY_CONFLICT",
                "Возврат с таким идентификатором уже зарегистрирован с другой суммой",
            )
        refunds = await repository.get_purchase_refunds(
            session,
            purchase.id,
        )
        total_refunded = sum(
            (refund.amount for refund in refunds),
            Decimal("0"),
        )
        return purchase, existing_refund, total_refunded

    if purchase.status != PurchaseStatus.CONFIRMED:
        raise ApiError(
            409,
            "PURCHASE_NOT_REFUNDABLE",
            "Покупку нельзя вернуть в текущем статусе",
        )

    refunds = await repository.get_purchase_refunds(
        session,
        purchase.id,
    )
    previous_refunded = sum(
        (refund.amount for refund in refunds),
        Decimal("0"),
    )
    total_refunded = previous_refunded + amount

    if total_refunded > purchase.total_amount:
        raise ApiError(
            409,
            "REFUND_AMOUNT_EXCEEDED",
            "Сумма возвратов превышает стоимость покупки",
        )

    refund = PurchaseRefund(
        purchase_id=purchase.id,
        external_id=refund_external_id,
        amount=amount,
        reason=reason,
    )
    await repository.create_purchase_refund(session, refund)

    await loyalty_service.apply_purchase_refund(
        session=session,
        purchase_id=purchase.id,
        refund_id=refund.id,
        user_id=purchase.user_id,
        refund_amount=amount,
        total_refunded=total_refunded,
        purchase_total=purchase.total_amount,
    )

    session.add(
        PurchaseEvent(
            purchase_id=purchase.id,
            status=PurchaseEventStatus.REFUNDED,
            actor_type=PurchaseEventActorType.STORE,
            actor_id=store_id,
            reason=reason,
        )
    )

    if total_refunded == purchase.total_amount:
        purchase.status = PurchaseStatus.REFUNDED

    await session.flush()

    return purchase, refund, total_refunded
