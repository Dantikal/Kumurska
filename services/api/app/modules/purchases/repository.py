"""Запросы к базе данных."""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.purchases.models import (
    Purchase,
    PurchaseEvent,
    PurchaseEventStatus,
    PurchaseItem,
    PurchaseQuote,
    PurchaseQuoteItem,
    PurchaseRefund,
)


async def get_purchase(
    session: AsyncSession,
    purchase_id: UUID,
    user_id: UUID,
) -> Purchase | None:
    stmt = select(Purchase).where(
        Purchase.id == purchase_id,
        Purchase.user_id == user_id,
    )

    return (await session.execute(stmt)).scalar_one_or_none()


async def get_purchase_items(
    session: AsyncSession,
    purchase_id: UUID,
) -> list[PurchaseItem]:
    stmt = (
        select(PurchaseItem)
        .where(PurchaseItem.purchase_id == purchase_id)
        .order_by(PurchaseItem.created_at.asc())
    )

    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_purchase_for_update(
    session: AsyncSession,
    purchase_id: UUID,
) -> Purchase | None:
    stmt = select(Purchase).where(Purchase.id == purchase_id).with_for_update()
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_purchase_for_update_by_external_id(
    session: AsyncSession,
    source: str,
    external_id: str,
    store_id: UUID,
) -> Purchase | None:
    stmt = (
        select(Purchase)
        .where(
            Purchase.source == source,
            Purchase.external_id == external_id,
            Purchase.store_id == store_id,
        )
        .with_for_update()
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_refund_by_external_id(
    session: AsyncSession,
    purchase_id: UUID,
    external_id: str,
) -> PurchaseRefund | None:
    stmt = select(PurchaseRefund).where(
        PurchaseRefund.purchase_id == purchase_id,
        PurchaseRefund.external_id == external_id,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_purchase_refunds(
    session: AsyncSession,
    purchase_id: UUID,
) -> list[PurchaseRefund]:
    stmt = (
        select(PurchaseRefund)
        .where(PurchaseRefund.purchase_id == purchase_id)
        .order_by(PurchaseRefund.created_at.asc())
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def create_purchase_refund(
    session: AsyncSession,
    refund: PurchaseRefund,
) -> PurchaseRefund:
    session.add(refund)
    await session.flush()
    return refund


async def get_purchase_by_external_id(
    session: AsyncSession,
    source: str,
    external_id: str,
) -> Purchase | None:
    stmt = select(Purchase).where(
        Purchase.source == source,
        Purchase.external_id == external_id,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def create_purchase(
    session: AsyncSession,
    purchase: Purchase,
) -> Purchase:
    session.add(purchase)
    await session.flush()
    return purchase


async def create_purchase_items(
    session: AsyncSession,
    items: list[PurchaseItem],
) -> list[PurchaseItem]:
    session.add_all(items)
    await session.flush()
    return items


async def get_total_amounts_by_ids(
    session: AsyncSession,
    purchase_ids: list[UUID],
    user_id: UUID,
) -> dict[UUID, Decimal]:
    if not purchase_ids:
        return {}

    stmt = select(Purchase.id, Purchase.total_amount).where(
        Purchase.id.in_(purchase_ids),
        Purchase.user_id == user_id,
    )

    result = await session.execute(stmt)
    return {purchase_id: total_amount for purchase_id, total_amount in result.all()}


async def get_quote_by_idempotency_key(
    session: AsyncSession,
    store_id: UUID,
    source: str,
    idempotency_key: str,
) -> PurchaseQuote | None:
    stmt = select(PurchaseQuote).where(
        PurchaseQuote.store_id == store_id,
        PurchaseQuote.source == source,
        PurchaseQuote.idempotency_key == idempotency_key,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_quote_for_update(
    session: AsyncSession,
    quote_id: UUID,
) -> PurchaseQuote | None:
    stmt = select(PurchaseQuote).where(PurchaseQuote.id == quote_id).with_for_update()
    return (await session.execute(stmt)).scalar_one_or_none()


async def create_quote(
    session: AsyncSession,
    quote: PurchaseQuote,
) -> PurchaseQuote:
    session.add(quote)
    await session.flush()
    return quote


async def create_quote_items(
    session: AsyncSession,
    items: list[PurchaseQuoteItem],
) -> list[PurchaseQuoteItem]:
    session.add_all(items)
    await session.flush()
    return items


async def get_quote_items(
    session: AsyncSession,
    quote_id: UUID,
) -> list[PurchaseQuoteItem]:
    stmt = (
        select(PurchaseQuoteItem)
        .where(PurchaseQuoteItem.quote_id == quote_id)
        .order_by(PurchaseQuoteItem.created_at.asc())
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_quote_by_external_id(
    session: AsyncSession,
    source: str,
    external_id: str,
) -> PurchaseQuote | None:
    stmt = select(PurchaseQuote).where(
        PurchaseQuote.source == source,
        PurchaseQuote.external_id == external_id,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_confirmed_event_by_quote_id(
    session: AsyncSession,
    quote_id: UUID,
) -> PurchaseEvent | None:
    stmt = (
        select(PurchaseEvent)
        .where(
            PurchaseEvent.quote_id == quote_id,
            PurchaseEvent.status == PurchaseEventStatus.CONFIRMED,
            PurchaseEvent.purchase_id.is_not(None),
        )
        .with_for_update()
    )
    return (await session.execute(stmt)).scalar_one_or_none()
