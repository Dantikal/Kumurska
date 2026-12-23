import base64
import binascii
import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.core.schemas import Page
from app.modules.loyalty import repository
from app.modules.loyalty.models import (
    BonusAccount,
    BonusTransaction,
    LoyaltyLevel,
    TransactionStatus,
    TransactionType,
)
from app.modules.loyalty.qr import create_qr_token
from app.modules.loyalty.schemas import (
    BonusAccountRead,
    BonusTransactionRead,
)
from app.modules.purchases import service as purchases_service


async def open_account(session: AsyncSession, user_id: uuid.UUID) -> BonusAccount:
    """Открывает бонусный счёт на начальном уровне в текущей транзакции, не коммитит."""
    level = await repository.get_entry_level(session, datetime.now(UTC))
    if level is None:
        raise ApiError(500, "LOYALTY_LEVEL_NOT_CONFIGURED", "Не настроен начальный уровень")
    account = BonusAccount(user_id=user_id, level_id=level.id, balance=0, accumulated_total=0)
    repository.add_account(session, account)
    await session.flush()
    return account


async def get_purchase_rewards(
    session: AsyncSession,
    purchase_id: uuid.UUID,
    user_id: uuid.UUID,
) -> tuple[int, int]:
    """Возвращает количество списанных баллов и начисленный кешбэк по покупке."""
    transactions = await repository.get_purchase_transactions(
        session,
        purchase_id,
        user_id,
    )

    points_redeemed = abs(
        sum(
            transaction.amount
            for transaction in transactions
            if transaction.type == TransactionType.REDEMPTION
        )
    )

    cashback_earned = sum(
        transaction.amount
        for transaction in transactions
        if transaction.type == TransactionType.ACCRUAL
    )

    return points_redeemed, cashback_earned


async def apply_purchase_refund(
    session: AsyncSession,
    purchase_id: UUID,
    refund_id: UUID,
    user_id: UUID,
    refund_amount: Decimal,
    total_refunded: Decimal,
    purchase_total: Decimal,
) -> None:
    """Компенсирует бонусные операции пропорционально возврату."""
    account_data = await repository.get_account_for_update(
        session,
        user_id,
    )

    if account_data is None:
        raise ApiError(
            404,
            "BONUS_ACCOUNT_NOT_FOUND",
            "Бонусный счёт не найден",
        )

    account, _ = account_data

    transactions = await repository.get_purchase_transactions(
        session,
        purchase_id,
        user_id,
    )

    points_redeemed = abs(
        sum(
            transaction.amount
            for transaction in transactions
            if transaction.type == TransactionType.REDEMPTION
        )
    )
    cashback_earned = sum(
        transaction.amount
        for transaction in transactions
        if transaction.type == TransactionType.ACCRUAL
    )

    previous_refunded = total_refunded - refund_amount

    points_before = int(Decimal(points_redeemed) * previous_refunded / purchase_total)
    points_after = (
        points_redeemed
        if total_refunded == purchase_total
        else int(Decimal(points_redeemed) * total_refunded / purchase_total)
    )

    cashback_before = int(Decimal(cashback_earned) * previous_refunded / purchase_total)
    cashback_after = (
        cashback_earned
        if total_refunded == purchase_total
        else int(Decimal(cashback_earned) * total_refunded / purchase_total)
    )

    points_to_restore = points_after - points_before
    cashback_to_reverse = cashback_after - cashback_before

    if points_to_restore:
        session.add(
            BonusTransaction(
                account_id=account.id,
                purchase_id=purchase_id,
                refund_id=refund_id,
                type=TransactionType.REFUND,
                amount=points_to_restore,
                reason="Возврат ранее списанных бонусов",
                status=TransactionStatus.CONFIRMED,
            )
        )

    if cashback_to_reverse:
        session.add(
            BonusTransaction(
                account_id=account.id,
                purchase_id=purchase_id,
                refund_id=refund_id,
                type=TransactionType.REFUND,
                amount=-cashback_to_reverse,
                reason="Отмена кешбэка по возврату",
                status=TransactionStatus.CONFIRMED,
            )
        )

    account.balance += points_to_restore - cashback_to_reverse

    await session.flush()


async def get_account(
    session: AsyncSession,
    user_id: uuid.UUID,
) -> BonusAccountRead:
    row = await repository.get_account_with_level(session, user_id)

    if row is None:
        raise ApiError(
            404,
            "BONUS_ACCOUNT_NOT_FOUND",
            "Бонусный счёт не найден",
        )

    account, level = row

    return BonusAccountRead(
        id=account.id,
        user_id=account.user_id,
        level_id=account.level_id,
        level_name=level.name,
        cashback_percent=level.cashback_percent,
        balance=account.balance,
        accumulated_total=account.accumulated_total,
        level_expires_at=account.level_expires_at,
        status=account.status.value,
        created_at=account.created_at,
        updated_at=account.updated_at,
    )


async def _apply_purchase_rewards_to_account(
    session: AsyncSession,
    purchase_id: uuid.UUID,
    account: BonusAccount,
    current_level: LoyaltyLevel,
    paid_amount: Decimal,
    points_to_redeem: int,
    purchased_at: datetime,
) -> tuple[int, int]:
    """Начисляет кешбэк и списывает баллы на уже заблокированном счёте."""
    if points_to_redeem > 0 and points_to_redeem > account.balance:
        raise ApiError(
            409,
            "INSUFFICIENT_POINTS",
            "Недостаточно бонусных баллов для списания",
        )

    level = await repository.get_level_for_purchase(
        session,
        current_level.threshold,
        purchased_at,
    )

    if level is None:
        raise ApiError(
            500,
            "LOYALTY_LEVEL_NOT_FOUND",
            "Не найден уровень лояльности на дату покупки",
        )

    cashback_earned = int(paid_amount * level.cashback_percent / Decimal("100"))

    if points_to_redeem > 0:
        redemption = BonusTransaction(
            account_id=account.id,
            purchase_id=purchase_id,
            type=TransactionType.REDEMPTION,
            amount=-points_to_redeem,
            status=TransactionStatus.CONFIRMED,
        )
        session.add(redemption)

    if cashback_earned > 0:
        accrual = BonusTransaction(
            account_id=account.id,
            purchase_id=purchase_id,
            type=TransactionType.ACCRUAL,
            amount=cashback_earned,
            status=TransactionStatus.CONFIRMED,
        )
        session.add(accrual)

    account.balance += cashback_earned - points_to_redeem
    account.accumulated_total += paid_amount

    await session.flush()

    return points_to_redeem, cashback_earned


async def apply_purchase_rewards(
    session: AsyncSession,
    purchase_id: uuid.UUID,
    user_id: uuid.UUID,
    paid_amount: Decimal,
    points_to_redeem: int,
    purchased_at: datetime,
    exclude_quote_id: uuid.UUID | None = None,
) -> tuple[int, int]:
    """Начисляет кешбэк и списывает баллы за подтверждённую покупку."""
    account_data = await repository.get_account_for_update(
        session,
        user_id,
    )

    if account_data is None:
        raise ApiError(
            404,
            "BONUS_ACCOUNT_NOT_FOUND",
            "Бонусный счёт не найден",
        )

    account, current_level = account_data
    await repository.expire_active_reservations(
        session,
        account.id,
        datetime.now(UTC),
    )
    reserved_points = await repository.get_active_reserved_points(
        session,
        account.id,
        datetime.now(UTC),
        exclude_quote_id=exclude_quote_id,
    )

    available_points = account.balance - reserved_points

    if points_to_redeem > 0 and points_to_redeem > available_points:
        raise ApiError(
            409,
            "INSUFFICIENT_POINTS",
            "Недостаточно свободных бонусных баллов для списания",
        )

    return await _apply_purchase_rewards_to_account(
        session=session,
        purchase_id=purchase_id,
        account=account,
        current_level=current_level,
        paid_amount=paid_amount,
        points_to_redeem=points_to_redeem,
        purchased_at=purchased_at,
    )


def _encode_transaction_cursor(transaction: BonusTransaction) -> str:
    payload = {
        "created_at": transaction.created_at.isoformat(),
        "id": str(transaction.id),
    }
    raw_cursor = json.dumps(payload, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw_cursor).decode()


def _decode_transaction_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw_cursor = base64.urlsafe_b64decode(cursor.encode())
        payload = json.loads(raw_cursor.decode())
        created_at = datetime.fromisoformat(payload["created_at"])
        transaction_id = UUID(payload["id"])
    except (
        binascii.Error,
        UnicodeDecodeError,
        ValueError,
        KeyError,
        TypeError,
        json.JSONDecodeError,
    ):
        raise ApiError(
            400,
            "INVALID_CURSOR",
            "Некорректный курсор пагинации",
        ) from None

    return created_at, transaction_id


async def list_transactions(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    cursor: str | None,
    limit: int,
) -> Page[BonusTransactionRead]:
    cursor_created_at: datetime | None = None
    cursor_id: UUID | None = None

    if cursor is not None:
        cursor_created_at, cursor_id = _decode_transaction_cursor(cursor)

    transactions = await repository.list_transactions(
        session,
        user_id,
        cursor_created_at,
        cursor_id,
        limit + 1,
    )

    has_next_page = len(transactions) > limit
    visible_transactions = transactions[:limit]

    purchase_ids = [
        transaction.purchase_id
        for transaction in visible_transactions
        if transaction.purchase_id is not None
    ]

    purchase_amounts = await purchases_service.get_total_amounts_by_ids(
        session,
        purchase_ids,
        user_id,
    )

    items = [
        BonusTransactionRead(
            id=transaction.id,
            account_id=transaction.account_id,
            purchase_id=transaction.purchase_id,
            purchase_amount=(
                purchase_amounts.get(transaction.purchase_id)
                if transaction.purchase_id is not None
                else None
            ),
            type=transaction.type.value,
            amount=transaction.amount,
            reason=transaction.reason,
            status=transaction.status.value,
            created_at=transaction.created_at,
        )
        for transaction in visible_transactions
    ]

    next_cursor = None
    if has_next_page and visible_transactions:
        next_cursor = _encode_transaction_cursor(visible_transactions[-1])

    return Page(items=items, next_cursor=next_cursor)


async def get_qr_token(
    session: AsyncSession,
    user_id: uuid.UUID,
) -> str:
    row = await repository.get_account_with_level(session, user_id)

    if row is None:
        raise ApiError(
            404,
            "BONUS_ACCOUNT_NOT_FOUND",
            "Бонусный счёт не найден",
        )

    account, _ = row

    return create_qr_token(account.id)
