import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ApiError
from app.modules.loyalty import repository as loyalty_repository
from app.modules.loyalty.models import PointReservation, ReservationStatus
from app.modules.loyalty.qr import consume_qr_token, verify_qr_token
from app.modules.pos.schemas import (
    POSCancelRequest,
    POSClientRead,
    POSConfirmRequest,
    POSQuoteRead,
    POSQuoteRequest,
)
from app.modules.purchases import repository as purchases_repository
from app.modules.purchases import service as purchases_service
from app.modules.purchases.models import (
    Purchase,
    PurchaseEvent,
    PurchaseEventActorType,
    PurchaseEventStatus,
    PurchaseQuote,
    PurchaseQuoteItem,
    PurchaseQuoteStatus,
)
from app.modules.purchases.schemas import PurchaseCreate, PurchaseItemCreate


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

    reserved_points = await loyalty_repository.get_active_reserved_points(
        session,
        account.id,
        datetime.now(UTC),
    )

    return POSClientRead(
        client_id=account.id,
        masked_name=mask_name(user.name),
        loyalty_level=level.name,
        cashback_percent=level.cashback_percent,
        balance=account.balance,
        redeemable_points=max(account.balance - reserved_points, 0),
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


def calculate_quote_request_hash(payload: POSQuoteRequest) -> bytes:
    request_data = payload.model_dump(mode="json")
    canonical_data = json.dumps(
        request_data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")

    return hashlib.sha256(canonical_data).digest()


async def create_quote(
    session: AsyncSession,
    store_id: uuid.UUID,
    payload: POSQuoteRequest,
    idempotency_key: str,
) -> POSQuoteRead:
    source = "pos"
    now = datetime.now(UTC)
    request_hash = calculate_quote_request_hash(payload)

    # Повторный запрос с тем же ключом.
    existing_quote = await purchases_repository.get_quote_by_idempotency_key(
        session,
        store_id,
        source,
        idempotency_key,
    )

    if existing_quote is not None:
        if existing_quote.request_hash != request_hash:
            raise ApiError(
                409,
                "IDEMPOTENCY_CONFLICT",
                "Этот Idempotency-Key уже использован с другим запросом",
            )

        return POSQuoteRead(
            quote_id=existing_quote.id,
            total_amount=existing_quote.total_amount,
            points_to_redeem=existing_quote.points_to_redeem,
            paid_amount=existing_quote.paid_amount,
            expires_at=existing_quote.expires_at,
            status=existing_quote.status.value,
        )

    # Проверяем, не зарегистрирован ли этот чек ранее.
    if payload.external_id is not None:
        existing_receipt_quote = await purchases_repository.get_quote_by_external_id(
            session,
            source,
            payload.external_id,
        )

        if existing_receipt_quote is not None:
            if (
                existing_receipt_quote.store_id != store_id
                or existing_receipt_quote.request_hash != request_hash
            ):
                raise ApiError(
                    409,
                    "IDEMPOTENCY_CONFLICT",
                    "Чек с таким external_id уже зарегистрирован с другими данными",
                )

            return POSQuoteRead(
                quote_id=existing_receipt_quote.id,
                total_amount=existing_receipt_quote.total_amount,
                points_to_redeem=existing_receipt_quote.points_to_redeem,
                paid_amount=existing_receipt_quote.paid_amount,
                expires_at=existing_receipt_quote.expires_at,
                status=existing_receipt_quote.status.value,
            )

        existing_purchase = await purchases_repository.get_purchase_by_external_id(
            session,
            source,
            payload.external_id,
        )

        if existing_purchase is not None:
            raise ApiError(
                409,
                "IDEMPOTENCY_CONFLICT",
                "Покупка с таким external_id уже зарегистрирована",
            )

    # Сначала блокируем бонусный счёт.
    account_data = await loyalty_repository.get_account_for_update_by_id(
        session,
        payload.client_id,
    )

    if account_data is None:
        raise ApiError(404, "CLIENT_NOT_FOUND", "Клиент не найден")

    account, level = account_data
    await loyalty_repository.expire_active_reservations(
        session,
        account.id,
        now,
    )
    # Дополнительно проверяем активность пользователя.
    client_data = await loyalty_repository.get_account_for_pos(
        session,
        payload.client_id,
    )

    if client_data is None:
        raise ApiError(404, "CLIENT_NOT_FOUND", "Клиент не найден")

    reserved_points = await loyalty_repository.get_active_reserved_points(
        session,
        account.id,
        now,
    )

    available_points = max(account.balance - reserved_points, 0)

    # Настройки программы лояльности.
    program_settings = await loyalty_repository.get_program_settings(session)

    max_redeem_percent = (
        program_settings.max_redeem_percent if program_settings is not None else Decimal("50.00")
    )

    max_redeem_points = int(
        (payload.total_amount * max_redeem_percent / Decimal("100")).to_integral_value(
            rounding=ROUND_FLOOR
        )
    )

    points_to_redeem = payload.points_to_redeem

    if points_to_redeem > max_redeem_points:
        raise ApiError(
            409,
            "REDEEM_LIMIT_EXCEEDED",
            "Запрошенное количество баллов превышает лимит списания",
        )

    if points_to_redeem > available_points:
        raise ApiError(
            409,
            "INSUFFICIENT_POINTS",
            "Недостаточно доступных баллов",
        )

    paid_amount = payload.total_amount - Decimal(points_to_redeem)
    expires_at = now + timedelta(seconds=settings.pos_quote_ttl_seconds)

    quote = PurchaseQuote(
        store_id=store_id,
        user_id=account.user_id,
        source=source,
        external_id=payload.external_id,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        receipt_number=payload.receipt_number,
        total_amount=payload.total_amount,
        paid_amount=paid_amount,
        points_to_redeem=points_to_redeem,
        purchased_at=payload.purchased_at,
        expires_at=expires_at,
        status=(
            PurchaseQuoteStatus.RESERVED if points_to_redeem > 0 else PurchaseQuoteStatus.CALCULATED
        ),
    )

    try:
        async with session.begin_nested():
            await purchases_repository.create_quote(session, quote)

            quote_items = [
                PurchaseQuoteItem(
                    quote_id=quote.id,
                    name=item.name,
                    quantity=item.quantity,
                    unit_price=item.unit_price,
                    line_total=item.line_total,
                )
                for item in payload.items
            ]

            await purchases_repository.create_quote_items(
                session,
                quote_items,
            )

            if points_to_redeem > 0:
                reservation = PointReservation(
                    quote_id=quote.id,
                    account_id=account.id,
                    points=points_to_redeem,
                    status=ReservationStatus.ACTIVE,
                    expires_at=expires_at,
                )
                session.add(reservation)

            event = PurchaseEvent(
                quote_id=quote.id,
                status=(
                    PurchaseEventStatus.RESERVED
                    if points_to_redeem > 0
                    else PurchaseEventStatus.CALCULATED
                ),
                actor_type=PurchaseEventActorType.STORE,
                actor_id=store_id,
                reason="POS quote created",
            )
            loyalty_repository.add_purchase_event(session, event)

            await session.flush()

    except IntegrityError:
        existing_quote = await purchases_repository.get_quote_by_idempotency_key(
            session,
            store_id,
            source,
            idempotency_key,
        )

        if existing_quote is None and payload.external_id is not None:
            existing_quote = await purchases_repository.get_quote_by_external_id(
                session,
                source,
                payload.external_id,
            )

        if existing_quote is not None:
            if existing_quote.store_id != store_id or existing_quote.request_hash != request_hash:
                raise ApiError(
                    409,
                    "IDEMPOTENCY_CONFLICT",
                    "Котировка с таким идентификатором уже существует с другими данными",
                ) from None

            return POSQuoteRead(
                quote_id=existing_quote.id,
                total_amount=existing_quote.total_amount,
                points_to_redeem=existing_quote.points_to_redeem,
                paid_amount=existing_quote.paid_amount,
                expires_at=existing_quote.expires_at,
                status=existing_quote.status.value,
            )

        raise

    return POSQuoteRead(
        quote_id=quote.id,
        total_amount=quote.total_amount,
        points_to_redeem=quote.points_to_redeem,
        paid_amount=quote.paid_amount,
        expires_at=quote.expires_at,
        status=quote.status.value,
    )


async def confirm_quote(
    session: AsyncSession,
    store_id: uuid.UUID,
    payload: POSConfirmRequest,
) -> Purchase | None:
    source = "pos"
    now = datetime.now(UTC)

    # Блокируем котировку от параллельного подтверждения.
    quote = await purchases_repository.get_quote_for_update(
        session,
        payload.quote_id,
    )

    if quote is None or quote.store_id != store_id:
        raise ApiError(
            404,
            "QUOTE_NOT_FOUND",
            "Котировка не найдена",
        )

    if quote.external_id is not None and quote.external_id != payload.external_id:
        raise ApiError(
            409,
            "IDEMPOTENCY_CONFLICT",
            "Котировка уже связана с другим external_id",
        )

    # Повторное подтверждение уже завершённой покупки.
    if quote.status == PurchaseQuoteStatus.CONFIRMED:
        event = await purchases_repository.get_confirmed_event_by_quote_id(
            session,
            quote.id,
        )

        if event is None:
            raise ApiError(
                409,
                "QUOTE_ALREADY_CONFIRMED",
                "Не удалось найти подтверждённую покупку для котировки",
            )

        purchase = await purchases_repository.get_purchase_by_external_id(
            session,
            source,
            payload.external_id,
        )

        if purchase is None or purchase.id != event.purchase_id:
            raise ApiError(
                409,
                "IDEMPOTENCY_CONFLICT",
                "Покупка не соответствует подтверждённой котировке",
            )

        return purchase

    if quote.status in (
        PurchaseQuoteStatus.CANCELLED,
        PurchaseQuoteStatus.EXPIRED,
    ):
        raise ApiError(
            409,
            "QUOTE_CANNOT_BE_CONFIRMED",
            "Эту котировку нельзя подтвердить",
        )

    # Проверяем, не использован ли external_id другой котировкой.
    existing_quote = await purchases_repository.get_quote_by_external_id(
        session,
        source,
        payload.external_id,
    )

    if existing_quote is not None and existing_quote.id != quote.id:
        raise ApiError(
            409,
            "IDEMPOTENCY_CONFLICT",
            "Этот external_id уже используется другой котировкой",
        )

    existing_purchase = await purchases_repository.get_purchase_by_external_id(
        session,
        source,
        payload.external_id,
    )

    if existing_purchase is not None:
        raise ApiError(
            409,
            "IDEMPOTENCY_CONFLICT",
            "Покупка с таким external_id уже существует",
        )

    # Сначала блокируем бонусный счёт.
    account_data = await loyalty_repository.get_account_for_update(
        session,
        quote.user_id,
    )

    if account_data is None:
        raise ApiError(
            404,
            "CLIENT_NOT_FOUND",
            "Бонусный счёт клиента не найден",
        )

    # Затем блокируем резерв.
    reservation = None

    if quote.points_to_redeem > 0:
        reservation = await loyalty_repository.get_reservation_for_update_by_quote_id(
            session,
            quote.id,
        )

        if reservation is None:
            raise ApiError(
                409,
                "RESERVATION_NOT_FOUND",
                "Резерв баллов для котировки не найден",
            )

    # Сохраняем истечение котировки и резерва.
    is_expired = quote.expires_at <= now or (
        reservation is not None
        and (reservation.status == ReservationStatus.EXPIRED or reservation.expires_at <= now)
    )

    if is_expired:
        quote.status = PurchaseQuoteStatus.EXPIRED

        if reservation is not None:
            reservation.status = ReservationStatus.EXPIRED

        event = PurchaseEvent(
            quote_id=quote.id,
            status=PurchaseEventStatus.EXPIRED,
            actor_type=PurchaseEventActorType.STORE,
            actor_id=store_id,
            reason="POS quote expired before confirmation",
        )
        loyalty_repository.add_purchase_event(session, event)

        await session.flush()
        return None

    if reservation is not None:
        if reservation.status != ReservationStatus.ACTIVE:
            raise ApiError(
                409,
                "RESERVATION_NOT_ACTIVE",
                "Резерв баллов больше не активен",
            )

        if reservation.account_id != account_data[0].id:
            raise ApiError(
                409,
                "RESERVATION_ACCOUNT_MISMATCH",
                "Резерв принадлежит другому бонусному счёту",
            )

        if reservation.points != quote.points_to_redeem:
            raise ApiError(
                409,
                "RESERVATION_POINTS_MISMATCH",
                "Количество зарезервированных баллов не совпадает с котировкой",
            )
    # Получаем позиции котировки.
    quote_items = await purchases_repository.get_quote_items(
        session,
        quote.id,
    )

    # Создаём покупку через существующий сервис.
    purchase_data = PurchaseCreate(
        source=source,
        external_id=payload.external_id,
        user_id=quote.user_id,
        items=[
            PurchaseItemCreate(
                name=item.name,
                quantity=item.quantity,
                unit_price=item.unit_price,
                line_total=item.line_total,
            )
            for item in quote_items
        ],
        total_amount=quote.total_amount,
        paid_amount=quote.paid_amount,
        purchased_at=quote.purchased_at,
        receipt_number=quote.receipt_number,
        points_redeemed=quote.points_to_redeem,
    )

    quote.external_id = payload.external_id

    purchase = await purchases_service.record_purchase(
        session,
        purchase_data,
        store_id=store_id,
    )

    # Существующая логика списания и начисления кешбэка.
    purchase = await purchases_service.confirm_purchase(
        session,
        purchase.id,
        exclude_quote_id=quote.id,
    )

    # Переносим резерв с котировки на покупку.
    if reservation is not None:
        reservation.quote_id = None
        reservation.purchase_id = purchase.id
        reservation.status = ReservationStatus.CONFIRMED

    quote.status = PurchaseQuoteStatus.CONFIRMED

    event = PurchaseEvent(
        quote_id=quote.id,
        purchase_id=purchase.id,
        status=PurchaseEventStatus.CONFIRMED,
        actor_type=PurchaseEventActorType.STORE,
        actor_id=store_id,
        reason="POS purchase confirmed",
    )
    loyalty_repository.add_purchase_event(session, event)

    await session.flush()

    return purchase


async def cancel_quote(
    session: AsyncSession,
    store_id: uuid.UUID,
    payload: POSCancelRequest,
) -> bool:
    """Отменить котировку и освободить зарезервированные баллы.

    Возвращает True, если котировка уже истекла.
    """
    quote = await purchases_repository.get_quote_for_update(
        session,
        payload.quote_id,
    )

    if quote is None or quote.store_id != store_id:
        raise ApiError(
            404,
            "QUOTE_NOT_FOUND",
            "Котировка не найдена",
        )

    if quote.status == PurchaseQuoteStatus.CANCELLED:
        return False

    if quote.status == PurchaseQuoteStatus.CONFIRMED:
        raise ApiError(
            409,
            "QUOTE_ALREADY_CONFIRMED",
            "Нельзя отменить уже подтверждённую покупку",
        )

    if quote.status == PurchaseQuoteStatus.EXPIRED:
        raise ApiError(
            409,
            "QUOTE_EXPIRED",
            "Срок действия котировки истёк",
        )

    reservation = await loyalty_repository.get_reservation_for_update_by_quote_id(
        session,
        quote.id,
    )

    now = datetime.now(UTC)
    reservation_expired = reservation is not None and (
        reservation.status == ReservationStatus.EXPIRED or reservation.expires_at <= now
    )

    if quote.expires_at <= now or reservation_expired:
        quote.status = PurchaseQuoteStatus.EXPIRED

        if reservation is not None and reservation.status == ReservationStatus.ACTIVE:
            reservation.status = ReservationStatus.EXPIRED

        event = PurchaseEvent(
            quote_id=quote.id,
            status=PurchaseEventStatus.EXPIRED,
            actor_type=PurchaseEventActorType.STORE,
            actor_id=store_id,
            reason="POS quote expired before cancellation",
        )
        loyalty_repository.add_purchase_event(session, event)

        await session.flush()
        return True

    if reservation is not None and reservation.status == ReservationStatus.ACTIVE:
        reservation.status = ReservationStatus.CANCELLED

    quote.status = PurchaseQuoteStatus.CANCELLED

    event = PurchaseEvent(
        quote_id=quote.id,
        status=PurchaseEventStatus.CANCELLED,
        actor_type=PurchaseEventActorType.STORE,
        actor_id=store_id,
        reason=payload.reason or "POS quote cancelled",
    )
    loyalty_repository.add_purchase_event(session, event)

    await session.flush()
    return False
