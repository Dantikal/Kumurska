import asyncio
import hashlib
import hmac
import json
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.core.errors import ApiError
from app.main import app
from app.modules.loyalty.models import (
    BonusAccount,
    BonusTransaction,
    PointReservation,
    ReservationStatus,
    TransactionStatus,
    TransactionType,
)
from app.modules.loyalty.qr import create_qr_token
from app.modules.loyalty.repository import (
    expire_active_reservations,
    get_active_reserved_points,
)
from app.modules.pos.models import POSRequestLog
from app.modules.pos.schemas import (
    POSCancelRequest,
    POSConfirmRequest,
    POSPurchaseItemCreate,
    POSQuoteRequest,
)
from app.modules.pos.service import (
    cancel_quote,
    confirm_quote,
    create_quote,
    identify_client,
    identify_client_by_qr,
    mask_name,
)
from app.modules.purchases.models import (
    Purchase,
    PurchaseEvent,
    PurchaseEventStatus,
    PurchaseQuote,
    PurchaseQuoteStatus,
    PurchaseRefund,
    PurchaseStatus,
)
from app.modules.purchases.service import refund_purchase
from app.modules.stores.models import Store, StoreStatus
from app.modules.stores.security import encrypt_api_secret
from app.modules.users.models import User, UserStatus


class FakeRedis:
    def __init__(self):
        self.storage = {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.storage:
            return None

        self.storage[key] = value
        return True


async def create_pos_store(
    session_factory,
    *,
    name="POS Test Store",
    api_key="test-pos-api-key",
    api_secret="test-pos-api-secret",
):
    async with session_factory() as session:
        store = Store(
            name=name,
            city="Bishkek",
            address="Test address",
            status=StoreStatus.ACTIVE,
            api_key=api_key,
            api_secret_encrypted=encrypt_api_secret(api_secret),
        )
        session.add(store)
        await session.commit()
        await session.refresh(store)

        store_id = store.id

    return store_id, api_key, api_secret


def make_pos_headers(
    api_key,
    api_secret,
    body,
    nonce=None,
    path="/api/v1/pos/identify",
):
    timestamp = str(int(time.time()))
    nonce = nonce or uuid.uuid4().hex

    body_hash = hashlib.sha256(body).hexdigest()

    canonical_string = f"POST\n{path}\n{timestamp}\n{nonce}\n{body_hash}"

    signature = hmac.new(
        api_secret.encode("utf-8"),
        canonical_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    return {
        "X-Api-Key": api_key,
        "X-Timestamp": timestamp,
        "X-Nonce": nonce,
        "X-Signature": signature,
        "X-Terminal-Id": "terminal-test-01",
        "Content-Type": "application/json",
    }


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Айгерим Садыкова", "Айгерим С."),
        ("Айгерим", "Айгерим"),
        ("", "Клиент"),
        ("   ", "Клиент"),
        (None, "Клиент"),
        ("Айгерим Садыкова Токтосунова", "Айгерим С."),
    ],
)
def test_mask_name(name, expected):
    assert mask_name(name) == expected


@pytest.mark.anyio
async def test_identify_client(session_factory, entry_level):
    async with session_factory() as session:
        user = User(
            phone="+996700000099",
            name="Айгерим Садыкова",
            birth_date=date(2000, 1, 1),
            password_hash=None,
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=1500,
            accumulated_total=Decimal("3000.00"),
        )
        session.add(account)
        await session.commit()

        result = await identify_client(session, account.id)

        assert result.client_id == account.id
        assert result.masked_name == "Айгерим С."
        assert result.loyalty_level == entry_level.name
        assert result.cashback_percent == entry_level.cashback_percent
        assert result.balance == 1500
        assert result.redeemable_points == 1500


@pytest.mark.anyio
async def test_identify_client_not_found(session_factory):
    async with session_factory() as session:
        with pytest.raises(ApiError) as exc_info:
            await identify_client(session, uuid.uuid4())

    assert exc_info.value.status_code == 404
    assert exc_info.value.code == "CLIENT_NOT_FOUND"


@pytest.mark.anyio
async def test_identify_client_by_qr(session_factory, entry_level):
    redis = FakeRedis()

    async with session_factory() as session:
        user = User(
            phone="+996700000098",
            name="Айгерим Садыкова",
            birth_date=date(2000, 1, 1),
            password_hash=None,
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=1500,
            accumulated_total=Decimal("3000.00"),
        )
        session.add(account)
        await session.commit()

        token = create_qr_token(account.id)

        result = await identify_client_by_qr(session, redis, token)

        assert result.client_id == account.id
        assert result.masked_name == "Айгерим С."
        assert result.balance == 1500
        assert result.redeemable_points == 1500
        assert len(redis.storage) == 1


@pytest.mark.anyio
async def test_identify_client_by_qr_rejects_reuse(session_factory, entry_level):
    redis = FakeRedis()

    async with session_factory() as session:
        user = User(
            phone="+996700000097",
            name="Айгерим Садыкова",
            birth_date=date(2000, 1, 1),
            password_hash=None,
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=1500,
            accumulated_total=Decimal("3000.00"),
        )
        session.add(account)
        await session.commit()

        token = create_qr_token(account.id)

        await identify_client_by_qr(session, redis, token)

        with pytest.raises(ApiError) as exc_info:
            await identify_client_by_qr(session, redis, token)

        assert exc_info.value.code == "QR_ALREADY_USED"


@pytest.mark.anyio
async def test_identify_client_by_qr_burns_token_for_blocked_user(session_factory, entry_level):
    redis = FakeRedis()

    async with session_factory() as session:
        user = User(
            phone="+996700000095",
            name="??????? ????????",
            birth_date=date(2000, 1, 1),
            password_hash=None,
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=1500,
            accumulated_total=Decimal("3000.00"),
        )
        session.add(account)
        await session.commit()

        token = create_qr_token(account.id)
        user.status = UserStatus.BLOCKED
        await session.commit()

        with pytest.raises(ApiError) as exc_info:
            await identify_client_by_qr(session, redis, token)

        assert exc_info.value.status_code == 404
        assert exc_info.value.code == "CLIENT_NOT_FOUND"
        assert len(redis.storage) == 1

        with pytest.raises(ApiError) as reuse_exc:
            await identify_client_by_qr(session, redis, token)

        assert reuse_exc.value.status_code == 409
        assert reuse_exc.value.code == "QR_ALREADY_USED"


@pytest.mark.anyio
async def test_pos_identify_client_success(api, session_factory, entry_level):
    async with session_factory() as session:
        user = User(
            phone="+996700000096",
            name="Айгерим Садыкова",
            birth_date=date(2000, 1, 1),
            password_hash=None,
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=1500,
            accumulated_total=Decimal("3000.00"),
        )
        session.add(account)
        await session.commit()
        account_id = account.id

    _, api_key, api_secret = await create_pos_store(session_factory)
    token = create_qr_token(account_id)

    body = json.dumps(
        {"qr_token": token},
        separators=(",", ":"),
    ).encode("utf-8")

    headers = make_pos_headers(api_key, api_secret, body)

    response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=headers,
    )

    assert response.status_code == 200

    data = response.json()
    assert data["client_id"] == str(account_id)
    assert data["masked_name"] == "Айгерим С."
    assert data["balance"] == 1500
    assert "phone" not in data
    assert "birth_date" not in data

    async with session_factory() as session:
        result = await session.execute(
            select(POSRequestLog).order_by(POSRequestLog.created_at.desc())
        )
        log = result.scalars().first()

    assert log is not None
    assert log.method == "POST"
    assert log.path == "/api/v1/pos/identify"
    assert log.status_code == 200
    assert log.result == "success"
    assert log.terminal_id == "terminal-test-01"

    serialized_log = " ".join(
        str(value)
        for value in (
            log.store_id,
            log.terminal_id,
            log.method,
            log.path,
            log.status_code,
            log.result,
            log.failure_reason,
        )
    )

    assert token not in serialized_log
    assert api_secret not in serialized_log
    assert "+996700000096" not in serialized_log
    assert "2000-01-01" not in serialized_log
    assert "Айгерим Садыкова" not in serialized_log


@pytest.mark.anyio
@pytest.mark.parametrize(
    "terminal_id",
    [
        "",
        "T" * 101,
        "   ",
        "terminal\n123",
        "terminal\t123",
    ],
)
async def test_pos_audit_ignores_invalid_terminal_id(
    api,
    session_factory,
    terminal_id,
):
    _, api_key, api_secret = await create_pos_store(session_factory)

    body = json.dumps(
        {"qr_token": "unused-test-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    headers = make_pos_headers(api_key, api_secret, body)
    headers["X-Terminal-Id"] = terminal_id

    response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=headers,
    )

    # QR-токен невалидный, но POS-аутентификация должна пройти.
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_QR"

    async with session_factory() as session:
        result = await session.execute(
            select(POSRequestLog).order_by(POSRequestLog.created_at.desc())
        )
        log = result.scalars().first()

    assert log is not None
    assert log.terminal_id is None


@pytest.mark.anyio
async def test_pos_identify_rejects_invalid_signature(api, session_factory):
    store_id, api_key, api_secret = await create_pos_store(session_factory)

    body = json.dumps(
        {"qr_token": "unused-test-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    headers = make_pos_headers(api_key, api_secret, body)
    headers["X-Signature"] = "0" * 64

    response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=headers,
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_POS_AUTH"
    assert response.json()["error"]["message"] == ("Недействительные учётные данные POS")

    async with session_factory() as session:
        result = await session.execute(
            select(POSRequestLog).where(POSRequestLog.store_id == store_id)
        )
        logs = result.scalars().all()

    assert len(logs) == 1
    assert logs[0].status_code == 401
    assert logs[0].result == "failure"


@pytest.mark.anyio
async def test_pos_identify_rejects_store_without_secret(api, session_factory):
    api_key = "store-without-secret"

    async with session_factory() as session:
        store = Store(
            name="Store Without POS Secret",
            city="Bishkek",
            address="Test address",
            status=StoreStatus.ACTIVE,
            api_key=api_key,
            api_secret_encrypted=None,
        )
        session.add(store)
        await session.commit()
        await session.refresh(store)

        store_id = store.id

    body = json.dumps(
        {"qr_token": "unused-test-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers={
            "X-Api-Key": api_key,
            "X-Timestamp": str(int(time.time())),
            "X-Nonce": uuid.uuid4().hex,
            "X-Signature": "0" * 64,
            "X-Terminal-Id": "terminal-test-01",
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_POS_AUTH"

    async with session_factory() as session:
        result = await session.execute(
            select(POSRequestLog).where(POSRequestLog.store_id == store_id)
        )
        logs = result.scalars().all()

    assert len(logs) == 1
    assert logs[0].status_code == 401
    assert logs[0].result == "failure"


@pytest.mark.anyio
async def test_pos_identify_rejects_reused_nonce(api, session_factory):
    _, api_key, api_secret = await create_pos_store(session_factory)

    body = json.dumps(
        {"qr_token": "unused-test-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    headers = make_pos_headers(api_key, api_secret, body)

    first_response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=headers,
    )
    second_response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=headers,
    )

    assert first_response.status_code == 401
    assert first_response.json()["error"]["code"] == "INVALID_QR"
    assert second_response.status_code == 401
    assert second_response.json()["error"]["code"] == "INVALID_POS_AUTH"


@pytest.mark.anyio
async def test_pos_identify_rejects_reused_qr(api, session_factory, entry_level):
    async with session_factory() as session:
        user = User(
            phone="+996700000097",
            name="Айгерим Садыкова",
            birth_date=date(2000, 1, 1),
            password_hash=None,
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=1500,
            accumulated_total=Decimal("3000.00"),
        )
        session.add(account)
        await session.commit()
        account_id = account.id

    _, api_key, api_secret = await create_pos_store(session_factory)
    token = create_qr_token(account_id)

    body = json.dumps(
        {"qr_token": token},
        separators=(",", ":"),
    ).encode("utf-8")

    first_headers = make_pos_headers(api_key, api_secret, body)
    second_headers = make_pos_headers(api_key, api_secret, body)

    first_response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=first_headers,
    )
    second_response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=second_headers,
    )

    assert first_response.status_code == 200
    assert second_response.status_code == 409
    assert second_response.json()["error"]["code"] == "QR_ALREADY_USED"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "timestamp",
    [
        " 1234567890",
        "1234567890 ",
        "+1234567890",
        "-1234567890",
        "123abc",
        "1" * 13,
    ],
)
async def test_pos_identify_rejects_malformed_timestamp(
    api,
    session_factory,
    timestamp,
):
    _, api_key, api_secret = await create_pos_store(session_factory)

    body = json.dumps(
        {"qr_token": "unused-test-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    headers = make_pos_headers(api_key, api_secret, body)
    headers["X-Timestamp"] = timestamp

    response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=headers,
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_POS_AUTH"


@pytest.mark.anyio
async def test_pos_identify_rejects_modified_body(api, session_factory):
    _, api_key, api_secret = await create_pos_store(session_factory)

    original_body = json.dumps(
        {"qr_token": "original-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    modified_body = json.dumps(
        {"qr_token": "modified-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    headers = make_pos_headers(api_key, api_secret, original_body)

    response = await api.post(
        "/api/v1/pos/identify",
        content=modified_body,
        headers=headers,
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_POS_AUTH"


@pytest.mark.anyio
async def test_pos_identify_accepts_signed_query_string(api, session_factory):
    _, api_key, api_secret = await create_pos_store(session_factory)

    body = json.dumps(
        {"qr_token": "unused-test-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    timestamp = str(int(time.time()))
    nonce = uuid.uuid4().hex
    path = "/api/v1/pos/identify?source=terminal"
    body_hash = hashlib.sha256(body).hexdigest()

    canonical_string = f"POST\n{path}\n{timestamp}\n{nonce}\n{body_hash}"

    signature = hmac.new(
        api_secret.encode("utf-8"),
        canonical_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    headers = {
        "X-Api-Key": api_key,
        "X-Timestamp": timestamp,
        "X-Nonce": nonce,
        "X-Signature": signature,
        "Content-Type": "application/json",
    }

    response = await api.post(
        path,
        content=body,
        headers=headers,
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_QR"


@pytest.mark.anyio
async def test_pos_identify_rejects_expired_timestamp(api, session_factory):
    _, api_key, api_secret = await create_pos_store(session_factory)

    body = json.dumps(
        {"qr_token": "unused-test-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    headers = make_pos_headers(api_key, api_secret, body)
    headers["X-Timestamp"] = str(int(time.time()) - 301)

    response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=headers,
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_POS_AUTH"


@pytest.mark.anyio
async def test_pos_nonce_is_isolated_between_stores(api, session_factory):
    _, first_api_key, first_api_secret = await create_pos_store(
        session_factory,
        name="POS Store One",
        api_key="test-pos-api-key-one",
        api_secret="test-pos-api-secret-one",
    )
    _, second_api_key, second_api_secret = await create_pos_store(
        session_factory,
        name="POS Store Two",
        api_key="test-pos-api-key-two",
        api_secret="test-pos-api-secret-two",
    )

    body = json.dumps(
        {"qr_token": "unused-test-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    nonce = uuid.uuid4().hex

    first_headers = make_pos_headers(
        first_api_key,
        first_api_secret,
        body,
        nonce=nonce,
    )
    second_headers = make_pos_headers(
        second_api_key,
        second_api_secret,
        body,
        nonce=nonce,
    )

    first_response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=first_headers,
    )
    second_response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=second_headers,
    )

    assert first_response.status_code == 401
    assert first_response.json()["error"]["code"] == "INVALID_QR"
    assert second_response.status_code == 401
    assert second_response.json()["error"]["code"] == "INVALID_QR"


@pytest.mark.anyio
async def test_pos_audit_failure_does_not_break_response(
    api,
    session_factory,
    monkeypatch,
):
    _, api_key, api_secret = await create_pos_store(session_factory)

    async def fail_to_save_audit(**kwargs):
        raise RuntimeError("Audit database unavailable")

    monkeypatch.setattr(
        "app.main.create_request_log",
        fail_to_save_audit,
    )

    body = json.dumps(
        {"qr_token": "unused-test-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    headers = make_pos_headers(api_key, api_secret, body)

    response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=headers,
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_QR"


@pytest.mark.anyio
async def test_non_pos_prefix_route_is_not_audited(api, session_factory):
    response = await api.post("/api/v1/possomething")

    assert response.status_code == 404

    async with session_factory() as session:
        result = await session.execute(select(POSRequestLog))
        logs = result.scalars().all()

    assert logs == []


@pytest.mark.anyio
async def test_pos_returns_503_when_redis_is_unavailable(
    api,
    session_factory,
):
    from redis.exceptions import RedisError

    from app.core.redis import get_redis

    class BrokenRedis:
        async def set(self, *args, **kwargs):
            raise RedisError("Redis unavailable")

    _, api_key, api_secret = await create_pos_store(session_factory)

    app.dependency_overrides[get_redis] = lambda: BrokenRedis()

    body = json.dumps(
        {"qr_token": "unused-test-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    headers = make_pos_headers(api_key, api_secret, body)

    response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=headers,
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "POS_SERVICE_UNAVAILABLE"


@pytest.mark.anyio
async def test_pos_returns_503_when_redis_fails_during_qr_consumption(
    api,
    session_factory,
    entry_level,
):
    from redis.exceptions import RedisError

    from app.core.redis import get_redis

    class PartiallyBrokenRedis:
        def __init__(self):
            self.calls = 0

        async def set(self, *args, **kwargs):
            self.calls += 1

            if self.calls == 1:
                return True

            raise RedisError("Redis unavailable during QR consumption")

    _, api_key, api_secret = await create_pos_store(session_factory)

    redis = PartiallyBrokenRedis()
    app.dependency_overrides[get_redis] = lambda: redis

    async with session_factory() as session:
        user = User(
            phone="+996700000095",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
            password_hash=None,
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=1500,
            accumulated_total=Decimal("3000.00"),
        )
        session.add(account)
        await session.commit()
        account_id = account.id

    qr_token = create_qr_token(account_id)
    body = json.dumps(
        {"qr_token": qr_token},
        separators=(",", ":"),
    ).encode("utf-8")
    headers = make_pos_headers(api_key, api_secret, body)

    response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=headers,
    )

    assert redis.calls == 2
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "POS_SERVICE_UNAVAILABLE"


@pytest.mark.anyio
async def test_pos_identify_rejects_unknown_api_key(api):
    body = json.dumps(
        {"qr_token": "unused-test-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    headers = make_pos_headers(
        "unknown-api-key",
        "unknown-api-secret",
        body,
    )

    response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=headers,
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_POS_AUTH"
    assert response.json()["error"]["message"] == ("Недействительные учётные данные POS")


@pytest.mark.anyio
async def test_pos_identify_rejects_inactive_store(
    api,
    session_factory,
):
    api_key = "inactive-store-api-key"
    api_secret = "inactive-store-api-secret"

    async with session_factory() as session:
        store = Store(
            name="Inactive POS Store",
            city="Bishkek",
            address="Test address",
            status=StoreStatus.CLOSED,
            api_key=api_key,
            api_secret_encrypted=encrypt_api_secret(api_secret),
        )
        session.add(store)
        await session.commit()

    body = json.dumps(
        {"qr_token": "unused-test-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    headers = make_pos_headers(api_key, api_secret, body)

    response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=headers,
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_POS_AUTH"
    assert response.json()["error"]["message"] == ("Недействительные учётные данные POS")


@pytest.mark.parametrize(
    "missing_header",
    [
        "X-Api-Key",
        "X-Timestamp",
        "X-Nonce",
        "X-Signature",
    ],
)
@pytest.mark.anyio
async def test_pos_identify_rejects_missing_auth_header(
    api,
    missing_header,
):
    body = json.dumps(
        {"qr_token": "unused-test-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    headers = make_pos_headers(
        "test-store-api-key",
        "test-store-api-secret",
        body,
    )
    headers.pop(missing_header)

    response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=headers,
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_POS_AUTH"
    assert response.json()["error"]["message"] == ("Недействительные учётные данные POS")


@pytest.mark.parametrize(
    ("offset", "expected_error"),
    [
        (-300, "INVALID_QR"),
        (300, "INVALID_QR"),
        (-301, "INVALID_POS_AUTH"),
        (301, "INVALID_POS_AUTH"),
    ],
)
@pytest.mark.anyio
async def test_pos_timestamp_boundary(
    api,
    session_factory,
    monkeypatch,
    offset,
    expected_error,
):
    fixed_time = 1_800_000_000
    monkeypatch.setattr(
        "app.modules.pos.dependencies.time.time",
        lambda: fixed_time,
    )

    _, api_key, api_secret = await create_pos_store(session_factory)

    body = json.dumps(
        {"qr_token": "unused-test-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    headers = make_pos_headers(api_key, api_secret, body)
    headers["X-Timestamp"] = str(fixed_time + offset)

    timestamp = headers["X-Timestamp"]
    nonce = headers["X-Nonce"]
    body_hash = hashlib.sha256(body).hexdigest()

    canonical_string = f"POST\n/api/v1/pos/identify\n{timestamp}\n{nonce}\n{body_hash}"

    headers["X-Signature"] = hmac.new(
        api_secret.encode("utf-8"),
        canonical_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    response = await api.post(
        "/api/v1/pos/identify",
        content=body,
        headers=headers,
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == expected_error


@pytest.mark.anyio
async def test_pos_rejects_concurrent_requests_with_same_nonce(
    api,
    session_factory,
):
    _, api_key, api_secret = await create_pos_store(session_factory)

    body = json.dumps(
        {"qr_token": "unused-test-token"},
        separators=(",", ":"),
    ).encode("utf-8")

    headers = make_pos_headers(
        api_key,
        api_secret,
        body,
        nonce="concurrent-test-nonce",
    )

    first_response, second_response = await asyncio.gather(
        api.post(
            "/api/v1/pos/identify",
            content=body,
            headers=headers,
        ),
        api.post(
            "/api/v1/pos/identify",
            content=body,
            headers=headers,
        ),
    )

    error_codes = {
        first_response.json()["error"]["code"],
        second_response.json()["error"]["code"],
    }

    assert first_response.status_code == 401
    assert second_response.status_code == 401
    assert error_codes == {"INVALID_POS_AUTH", "INVALID_QR"}


@pytest.mark.anyio
async def test_pos_rejects_concurrent_reuse_of_same_qr(
    api,
    session_factory,
    entry_level,
):
    async with session_factory() as session:
        user = User(
            phone="+996700000095",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
            password_hash=None,
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=1500,
            accumulated_total=Decimal("3000.00"),
        )
        session.add(account)
        await session.commit()
        account_id = account.id

    _, api_key, api_secret = await create_pos_store(session_factory)
    token = create_qr_token(account_id)

    body = json.dumps(
        {"qr_token": token},
        separators=(",", ":"),
    ).encode("utf-8")

    first_headers = make_pos_headers(
        api_key,
        api_secret,
        body,
        nonce="concurrent-qr-nonce-one",
    )
    second_headers = make_pos_headers(
        api_key,
        api_secret,
        body,
        nonce="concurrent-qr-nonce-two",
    )

    first_response, second_response = await asyncio.gather(
        api.post(
            "/api/v1/pos/identify",
            content=body,
            headers=first_headers,
        ),
        api.post(
            "/api/v1/pos/identify",
            content=body,
            headers=second_headers,
        ),
    )

    assert sorted([first_response.status_code, second_response.status_code]) == [200, 409]

    error_response = first_response if first_response.status_code == 409 else second_response
    assert error_response.json()["error"]["code"] == "QR_ALREADY_USED"


@pytest.mark.parametrize(
    ("quantity", "unit_price", "line_total"),
    [
        (2, Decimal("100.00"), Decimal("200.00")),
        (1, Decimal("0.00"), Decimal("0.00")),
        (3, Decimal("10.50"), Decimal("31.50")),
    ],
)
def test_pos_purchase_item_valid(quantity, unit_price, line_total):
    item = POSPurchaseItemCreate(
        name="Товар",
        quantity=quantity,
        unit_price=unit_price,
        line_total=line_total,
    )

    assert item.line_total == line_total


@pytest.mark.parametrize(
    ("quantity", "unit_price", "line_total"),
    [
        (2, Decimal("100.00"), Decimal("150.00")),
        (0, Decimal("100.00"), Decimal("0.00")),
        (1, Decimal("-10.00"), Decimal("-10.00")),
    ],
)
def test_pos_purchase_item_invalid(quantity, unit_price, line_total):
    with pytest.raises(ValidationError):
        POSPurchaseItemCreate(
            name="Товар",
            quantity=quantity,
            unit_price=unit_price,
            line_total=line_total,
        )


def test_pos_purchase_item_rejects_blank_name():
    with pytest.raises(ValidationError):
        POSPurchaseItemCreate(
            name="   ",
            quantity=1,
            unit_price=Decimal("100.00"),
            line_total=Decimal("100.00"),
        )


def test_pos_quote_valid():
    quote = POSQuoteRequest(
        client_id=uuid.uuid4(),
        items=[
            {
                "name": "Товар 1",
                "quantity": 2,
                "unit_price": Decimal("100.00"),
                "line_total": Decimal("200.00"),
            },
            {
                "name": "Товар 2",
                "quantity": 1,
                "unit_price": Decimal("50.00"),
                "line_total": Decimal("50.00"),
            },
        ],
        total_amount=Decimal("250.00"),
        purchased_at="2026-12-14T10:00:00Z",
    )

    assert quote.total_amount == Decimal("250.00")
    assert len(quote.items) == 2


def test_pos_quote_rejects_incorrect_total():
    with pytest.raises(ValidationError):
        POSQuoteRequest(
            client_id=uuid.uuid4(),
            items=[
                {
                    "name": "Товар",
                    "quantity": 2,
                    "unit_price": Decimal("100.00"),
                    "line_total": Decimal("200.00"),
                },
            ],
            total_amount=Decimal("150.00"),
            purchased_at="2026-12-14T10:00:00Z",
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("expires_delta", "reservation_status", "expected_redeemable"),
    [
        (timedelta(minutes=5), ReservationStatus.ACTIVE, 1100),
        (timedelta(minutes=-5), ReservationStatus.ACTIVE, 1500),
        (timedelta(minutes=5), ReservationStatus.CANCELLED, 1500),
    ],
)
async def test_identify_client_subtracts_active_reservations(
    session_factory,
    entry_level,
    expires_delta,
    reservation_status,
    expected_redeemable,
):
    async with session_factory() as session:
        user = User(
            phone="+996700000088",
            name="Айгерим Садыкова",
            birth_date=date(2000, 1, 1),
            password_hash=None,
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=1500,
            accumulated_total=Decimal("3000.00"),
        )
        session.add(account)
        await session.flush()

        purchase = Purchase(
            user_id=user.id,
            source="pos",
            external_id="test-reservation-001",
            total_amount=Decimal("1000.00"),
            paid_amount=Decimal("1000.00"),
            points_to_redeem=0,
            purchased_at=datetime.now(UTC),
            status=PurchaseStatus.PENDING,
        )
        session.add(purchase)
        await session.flush()

        reservation = PointReservation(
            purchase_id=purchase.id,
            account_id=account.id,
            points=400,
            status=reservation_status,
            expires_at=datetime.now(UTC) + expires_delta,
        )
        session.add(reservation)
        await session.commit()

        result = await identify_client(session, account.id)

        assert result.balance == 1500
        assert result.redeemable_points == expected_redeemable


def make_quote_payload(
    client_id: uuid.UUID,
    *,
    points_to_redeem: int = 100,
    external_id: str | None = None,
) -> POSQuoteRequest:
    return POSQuoteRequest(
        client_id=client_id,
        items=[
            {
                "name": "Товар",
                "quantity": 1,
                "unit_price": Decimal("500.00"),
                "line_total": Decimal("500.00"),
            }
        ],
        total_amount=Decimal("500.00"),
        purchased_at=datetime.now(UTC),
        external_id=external_id,
        points_to_redeem=points_to_redeem,
    )


@pytest.mark.anyio
async def test_create_quote_reserves_points(session_factory, entry_level):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000071",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        payload = make_quote_payload(account.id, points_to_redeem=100)

        result = await create_quote(
            session,
            store_id,
            payload,
            idempotency_key="quote-test-001",
        )
        await session.commit()

        assert result.total_amount == Decimal("500.00")
        assert result.points_to_redeem == 100
        assert result.paid_amount == Decimal("400.00")
        assert result.status == PurchaseQuoteStatus.RESERVED.value

        reservation_result = await session.execute(
            select(PointReservation).where(PointReservation.quote_id == result.quote_id)
        )
        reservation = reservation_result.scalar_one()

        assert reservation.account_id == account.id
        assert reservation.points == 100
        assert reservation.status == ReservationStatus.ACTIVE

        event_result = await session.execute(
            select(PurchaseEvent).where(PurchaseEvent.quote_id == result.quote_id)
        )
        event = event_result.scalar_one()

        assert event.status == PurchaseEventStatus.RESERVED


@pytest.mark.anyio
async def test_create_quote_without_redemption(session_factory, entry_level):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000072",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        payload = make_quote_payload(account.id, points_to_redeem=0)

        result = await create_quote(
            session,
            store_id,
            payload,
            idempotency_key="quote-test-002",
        )
        await session.commit()

        assert result.points_to_redeem == 0
        assert result.paid_amount == Decimal("500.00")
        assert result.status == PurchaseQuoteStatus.CALCULATED.value

        reservation_result = await session.execute(
            select(PointReservation).where(PointReservation.quote_id == result.quote_id)
        )
        assert reservation_result.scalar_one_or_none() is None


@pytest.mark.anyio
async def test_create_quote_idempotency_key_returns_existing_quote(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000073",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        payload = make_quote_payload(account.id)

        first = await create_quote(
            session,
            store_id,
            payload,
            idempotency_key="quote-test-003",
        )
        await session.commit()

        second = await create_quote(
            session,
            store_id,
            payload,
            idempotency_key="quote-test-003",
        )

        assert second.quote_id == first.quote_id

        reservations = await session.execute(
            select(PointReservation).where(PointReservation.quote_id == first.quote_id)
        )
        assert len(reservations.scalars().all()) == 1


@pytest.mark.anyio
async def test_create_quote_idempotency_key_rejects_changed_payload(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000074",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        first_payload = make_quote_payload(account.id, points_to_redeem=100)

        await create_quote(
            session,
            store_id,
            first_payload,
            idempotency_key="quote-test-004",
        )
        await session.commit()

        changed_payload = make_quote_payload(account.id, points_to_redeem=150)

        with pytest.raises(ApiError) as exc_info:
            await create_quote(
                session,
                store_id,
                changed_payload,
                idempotency_key="quote-test-004",
            )

        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "IDEMPOTENCY_CONFLICT"


@pytest.mark.anyio
async def test_create_quote_handles_concurrent_duplicate_requests(
    session_factory,
    entry_level,
    monkeypatch,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000190",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()
        client_id = account.id

    payload = make_quote_payload(client_id)
    idempotency_key = str(uuid.uuid4())

    from app.modules.pos import service as pos_service

    original_lookup = pos_service.purchases_repository.get_quote_by_idempotency_key
    lookup_calls = 0
    both_checked = asyncio.Event()

    async def synchronized_lookup(session, lookup_store_id, source, key):
        nonlocal lookup_calls
        lookup_calls += 1

        if lookup_calls == 2:
            both_checked.set()

        if lookup_calls <= 2:
            await both_checked.wait()

        return await original_lookup(session, lookup_store_id, source, key)

    monkeypatch.setattr(
        pos_service.purchases_repository,
        "get_quote_by_idempotency_key",
        synchronized_lookup,
    )

    async def create_concurrently():
        async with session_factory() as session:
            result = await create_quote(
                session,
                store_id,
                payload,
                idempotency_key,
            )
            await session.commit()
            return result.quote_id

    first_id, second_id = await asyncio.gather(
        create_concurrently(),
        create_concurrently(),
    )

    assert first_id == second_id

    async with session_factory() as session:
        quotes = await session.execute(
            select(PurchaseQuote).where(
                PurchaseQuote.store_id == store_id,
                PurchaseQuote.idempotency_key == idempotency_key,
            )
        )
        assert len(quotes.scalars().all()) == 1


@pytest.mark.anyio
async def test_create_quote_rejects_concurrent_conflicting_requests(
    session_factory,
    entry_level,
    monkeypatch,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000191",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()
        client_id = account.id

    payload = make_quote_payload(client_id, points_to_redeem=100)
    changed_payload = make_quote_payload(client_id, points_to_redeem=150)
    idempotency_key = str(uuid.uuid4())

    from app.modules.pos import service as pos_service

    original_lookup = pos_service.purchases_repository.get_quote_by_idempotency_key
    lookup_calls = 0
    both_checked = asyncio.Event()

    async def synchronized_lookup(session, lookup_store_id, source, key):
        nonlocal lookup_calls
        lookup_calls += 1

        if lookup_calls == 2:
            both_checked.set()

        if lookup_calls <= 2:
            await both_checked.wait()

        return await original_lookup(session, lookup_store_id, source, key)

    monkeypatch.setattr(
        pos_service.purchases_repository,
        "get_quote_by_idempotency_key",
        synchronized_lookup,
    )

    async def create_concurrently(request_payload):
        async with session_factory() as session:
            result = await create_quote(
                session,
                store_id,
                request_payload,
                idempotency_key,
            )
            await session.commit()
            return result.quote_id

    results = await asyncio.gather(
        create_concurrently(payload),
        create_concurrently(changed_payload),
        return_exceptions=True,
    )

    successful = [result for result in results if isinstance(result, uuid.UUID)]
    errors = [result for result in results if isinstance(result, ApiError)]

    assert len(successful) == 1
    assert len(errors) == 1
    assert errors[0].status_code == 409
    assert errors[0].code == "IDEMPOTENCY_CONFLICT"

    async with session_factory() as session:
        quotes = await session.execute(
            select(PurchaseQuote).where(
                PurchaseQuote.store_id == store_id,
                PurchaseQuote.idempotency_key == idempotency_key,
            )
        )
        saved_quotes = quotes.scalars().all()

        assert len(saved_quotes) == 1
        assert saved_quotes[0].id == successful[0]


@pytest.mark.anyio
async def test_create_quote_prevents_concurrent_over_reservation(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000192",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()
        client_id = account.id

    payload = make_quote_payload(client_id, points_to_redeem=200)

    async def create_concurrently():
        async with session_factory() as session:
            result = await create_quote(
                session,
                store_id,
                payload,
                str(uuid.uuid4()),
            )
            await session.commit()
            return result.quote_id

    results = await asyncio.gather(
        create_concurrently(),
        create_concurrently(),
        return_exceptions=True,
    )

    successful = [result for result in results if isinstance(result, uuid.UUID)]
    errors = [result for result in results if isinstance(result, ApiError)]

    assert len(successful) == 1
    assert len(errors) == 1
    assert errors[0].status_code == 409
    assert errors[0].code == "INSUFFICIENT_POINTS"

    async with session_factory() as session:
        reservations_result = await session.execute(
            select(PointReservation).where(
                PointReservation.account_id == client_id,
                PointReservation.status == ReservationStatus.ACTIVE,
            )
        )
        reservations = reservations_result.scalars().all()

        assert len(reservations) == 1
        assert reservations[0].points == 200

        quotes_result = await session.execute(
            select(PurchaseQuote).where(PurchaseQuote.store_id == store_id)
        )
        assert len(quotes_result.scalars().all()) == 1


@pytest.mark.anyio
async def test_create_quote_external_id_returns_existing_quote(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000075",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        payload = make_quote_payload(
            account.id,
            external_id="receipt-external-001",
        )

        first = await create_quote(
            session,
            store_id,
            payload,
            idempotency_key="quote-external-001",
        )
        await session.commit()

        second = await create_quote(
            session,
            store_id,
            payload,
            idempotency_key="quote-external-002",
        )

        assert second.quote_id == first.quote_id


@pytest.mark.anyio
async def test_create_quote_external_id_rejects_changed_payload(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000076",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        first_payload = make_quote_payload(
            account.id,
            points_to_redeem=100,
            external_id="receipt-external-002",
        )

        await create_quote(
            session,
            store_id,
            first_payload,
            idempotency_key="quote-external-003",
        )
        await session.commit()

        changed_payload = make_quote_payload(
            account.id,
            points_to_redeem=150,
            external_id="receipt-external-002",
        )

        with pytest.raises(ApiError) as exc_info:
            await create_quote(
                session,
                store_id,
                changed_payload,
                idempotency_key="quote-external-004",
            )

        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "IDEMPOTENCY_CONFLICT"


@pytest.mark.anyio
async def test_create_quote_rejects_points_above_redeem_limit(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000077",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=500,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        payload = make_quote_payload(account.id, points_to_redeem=251)

        with pytest.raises(ApiError) as exc_info:
            await create_quote(
                session,
                store_id,
                payload,
                idempotency_key="quote-limit-001",
            )

        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "REDEEM_LIMIT_EXCEEDED"


@pytest.mark.anyio
async def test_create_quote_rejects_insufficient_points(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000078",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=50,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        payload = make_quote_payload(account.id, points_to_redeem=100)

        with pytest.raises(ApiError) as exc_info:
            await create_quote(
                session,
                store_id,
                payload,
                idempotency_key="quote-balance-001",
            )

        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "INSUFFICIENT_POINTS"


@pytest.mark.anyio
async def test_confirm_quote_confirms_purchase_idempotently(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000079",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote_payload = make_quote_payload(
            account.id,
            points_to_redeem=100,
        )

        quote = await create_quote(
            session,
            store_id,
            quote_payload,
            idempotency_key="confirm-quote-test-001",
        )
        await session.commit()

        confirm_payload = POSConfirmRequest(
            quote_id=quote.quote_id,
            external_id="receipt-confirm-001",
        )

        first_purchase = await confirm_quote(
            session,
            store_id,
            confirm_payload,
        )
        await session.commit()

        assert first_purchase is not None
        assert first_purchase.status == PurchaseStatus.CONFIRMED
        assert first_purchase.total_amount == Decimal("500.00")
        assert first_purchase.paid_amount == Decimal("400.00")

        transactions_result = await session.execute(
            select(BonusTransaction).where(
                BonusTransaction.purchase_id == first_purchase.id,
            )
        )
        transactions_before = transactions_result.scalars().all()

        redemption_transactions = [
            transaction
            for transaction in transactions_before
            if transaction.type == TransactionType.REDEMPTION
        ]

        assert len(redemption_transactions) == 1
        assert redemption_transactions[0].amount == -100
        assert redemption_transactions[0].status == TransactionStatus.CONFIRMED

        second_purchase = await confirm_quote(
            session,
            store_id,
            confirm_payload,
        )
        await session.commit()

        assert second_purchase.id == first_purchase.id

        transactions_result = await session.execute(
            select(BonusTransaction).where(
                BonusTransaction.purchase_id == first_purchase.id,
            )
        )
        transactions_after = transactions_result.scalars().all()

        assert len(transactions_after) == len(transactions_before)


@pytest.mark.anyio
async def test_refund_purchase_partially_restores_points_and_reverses_cashback(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000090",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="partial-refund-test-001",
        )
        await session.commit()

        purchase = await confirm_quote(
            session,
            store_id,
            POSConfirmRequest(
                quote_id=quote.quote_id,
                external_id="partial-refund-purchase-001",
            ),
        )
        await session.commit()

        await session.refresh(account)
        balance_before = account.balance

        _, refund, total_refunded = await refund_purchase(
            session,
            store_id,
            refund_external_id="partial-refund-001",
            amount=Decimal("250.00"),
            purchase_id=purchase.id,
        )
        await session.commit()
        await session.refresh(account)

        assert refund.amount == Decimal("250.00")
        assert total_refunded == Decimal("250.00")
        assert account.balance == balance_before + 44

        transactions_result = await session.execute(
            select(BonusTransaction).where(
                BonusTransaction.refund_id == refund.id,
            )
        )
        refund_transactions = transactions_result.scalars().all()

        assert len(refund_transactions) == 2
        assert sum(transaction.amount for transaction in refund_transactions) == 44
        assert {transaction.amount for transaction in refund_transactions} == {50, -6}
        duplicate_purchase, duplicate_refund, duplicate_total = await refund_purchase(
            session,
            store_id,
            refund_external_id="partial-refund-001",
            amount=Decimal("250.00"),
            purchase_id=purchase.id,
        )
        await session.commit()
        await session.refresh(account)

        assert duplicate_purchase.id == purchase.id
        assert duplicate_refund.id == refund.id
        assert duplicate_total == Decimal("250.00")
        assert account.balance == balance_before + 44

        transactions_result = await session.execute(
            select(BonusTransaction).where(
                BonusTransaction.refund_id == refund.id,
            )
        )
        assert len(transactions_result.scalars().all()) == 2


@pytest.mark.anyio
async def test_refund_purchase_rejects_cumulative_amount_exceeding_purchase_total(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000092",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="cumulative-refund-test-001",
        )
        await session.commit()

        purchase = await confirm_quote(
            session,
            store_id,
            POSConfirmRequest(
                quote_id=quote.quote_id,
                external_id="cumulative-refund-purchase-001",
            ),
        )
        await session.commit()

        await refund_purchase(
            session,
            store_id,
            refund_external_id="cumulative-refund-001",
            amount=Decimal("300.00"),
            purchase_id=purchase.id,
        )
        await session.commit()
        await session.refresh(account)

        balance_after_first_refund = account.balance

        with pytest.raises(ApiError) as exc_info:
            await refund_purchase(
                session,
                store_id,
                refund_external_id="cumulative-refund-002",
                amount=Decimal("250.00"),
                purchase_id=purchase.id,
            )

        assert exc_info.value.code == "REFUND_AMOUNT_EXCEEDED"

        await session.rollback()
        await session.refresh(account)
        await session.refresh(purchase)

        assert account.balance == balance_after_first_refund
        assert purchase.status == PurchaseStatus.CONFIRMED

        refunds_result = await session.execute(
            select(PurchaseRefund).where(
                PurchaseRefund.purchase_id == purchase.id,
            )
        )
        refunds = refunds_result.scalars().all()

        assert len(refunds) == 1
        assert refunds[0].amount == Decimal("300.00")


@pytest.mark.anyio
async def test_refund_purchase_rejects_duplicate_external_id_with_different_amount(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000093",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="refund-idempotency-test-001",
        )
        await session.commit()

        purchase = await confirm_quote(
            session,
            store_id,
            POSConfirmRequest(
                quote_id=quote.quote_id,
                external_id="refund-idempotency-purchase-001",
            ),
        )
        await session.commit()

        _, first_refund, _ = await refund_purchase(
            session,
            store_id,
            refund_external_id="refund-idempotency-001",
            amount=Decimal("100.00"),
            purchase_id=purchase.id,
        )
        first_refund_id = first_refund.id
        first_refund_purchase_id = first_refund.purchase_id
        await session.commit()
        await session.refresh(account)

        balance_after_first_refund = account.balance

        with pytest.raises(ApiError) as exc_info:
            await refund_purchase(
                session,
                store_id,
                refund_external_id="refund-idempotency-001",
                amount=Decimal("150.00"),
                purchase_id=purchase.id,
            )

        assert exc_info.value.code == "IDEMPOTENCY_CONFLICT"

        await session.rollback()
        await session.refresh(account)

        assert account.balance == balance_after_first_refund

        refunds_result = await session.execute(
            select(PurchaseRefund).where(
                PurchaseRefund.purchase_id == first_refund_purchase_id,
            )
        )
        refunds = refunds_result.scalars().all()

        assert len(refunds) == 1
        assert refunds[0].id == first_refund_id
        assert refunds[0].amount == Decimal("100.00")


@pytest.mark.anyio
async def test_refund_purchase_fully_after_partial_refund(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000091",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="full-refund-test-001",
        )
        await session.commit()

        purchase = await confirm_quote(
            session,
            store_id,
            POSConfirmRequest(
                quote_id=quote.quote_id,
                external_id="refund-idempotency-purchase-001",
            ),
        )

        await session.commit()

        await session.refresh(account)
        balance_before = account.balance

        await refund_purchase(
            session,
            store_id,
            refund_external_id="full-refund-part-001",
            amount=Decimal("250.00"),
            purchase_id=purchase.id,
        )
        await session.commit()

        _, _, total_refunded = await refund_purchase(
            session,
            store_id,
            refund_external_id="full-refund-part-002",
            amount=Decimal("250.00"),
            purchase_id=purchase.id,
        )
        await session.commit()
        await session.refresh(account)
        await session.refresh(purchase)

        assert total_refunded == Decimal("500.00")
        assert purchase.status == PurchaseStatus.REFUNDED
        assert account.balance == balance_before + 88

        transactions_result = await session.execute(
            select(BonusTransaction).where(
                BonusTransaction.purchase_id == purchase.id,
                BonusTransaction.type == TransactionType.REFUND,
            )
        )
        refund_transactions = transactions_result.scalars().all()

        assert len(refund_transactions) == 4
        assert sum(transaction.amount for transaction in refund_transactions) == 88
        assert {transaction.amount for transaction in refund_transactions} == {50, -6}
        assert all(transaction.refund_id is not None for transaction in refund_transactions)


@pytest.mark.anyio
async def test_get_active_reserved_points_does_not_expire_old_reservations(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000081",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="auto-expire-reservation-001",
        )
        await session.commit()

        reservation_result = await session.execute(
            select(PointReservation).where(
                PointReservation.quote_id == quote.quote_id,
            )
        )
        reservation = reservation_result.scalar_one()

        reservation.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()

        reserved_points = await get_active_reserved_points(
            session,
            account.id,
            datetime.now(UTC),
        )

        await session.refresh(reservation)

        assert reserved_points == 0
        assert reservation.status == ReservationStatus.ACTIVE

        await expire_active_reservations(
            session,
            account.id,
            datetime.now(UTC),
        )
        await session.commit()
        await session.refresh(reservation)

        assert reservation.status == ReservationStatus.EXPIRED


@pytest.mark.anyio
async def test_confirm_quote_expires_quote_and_reservation(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000080",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="confirm-expired-001",
        )
        await session.commit()

        quote_record = await session.get(PurchaseQuote, quote.quote_id)
        reservation_result = await session.execute(
            select(PointReservation).where(
                PointReservation.quote_id == quote.quote_id,
            )
        )
        reservation = reservation_result.scalar_one()

        expired_at = datetime.now(UTC) - timedelta(seconds=1)
        quote_record.expires_at = expired_at
        reservation.expires_at = expired_at
        await session.commit()

        result = await confirm_quote(
            session,
            store_id,
            POSConfirmRequest(
                quote_id=quote.quote_id,
                external_id="receipt-expired-001",
            ),
        )

        assert result is None

        await session.commit()

        await session.refresh(quote_record)
        await session.refresh(reservation)

        assert quote_record.status == PurchaseQuoteStatus.EXPIRED
        assert reservation.status == ReservationStatus.EXPIRED

        events_result = await session.execute(
            select(PurchaseEvent).where(
                PurchaseEvent.quote_id == quote.quote_id,
            )
        )
        events = events_result.scalars().all()

        assert any(event.status == PurchaseEventStatus.EXPIRED for event in events)


@pytest.mark.anyio
async def test_cancel_expired_quote_marks_quote_and_reservation_expired(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000089",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="cancel-expired-001",
        )
        await session.commit()

        quote_record = await session.get(PurchaseQuote, quote.quote_id)
        reservation_result = await session.execute(
            select(PointReservation).where(
                PointReservation.quote_id == quote.quote_id,
            )
        )
        reservation = reservation_result.scalar_one()

        expired_at = datetime.now(UTC) - timedelta(seconds=1)
        quote_record.expires_at = expired_at
        reservation.expires_at = expired_at
        await session.commit()

        result = await cancel_quote(
            session,
            store_id,
            POSCancelRequest(quote_id=quote.quote_id),
        )

        assert result is True

        await session.commit()
        await session.refresh(quote_record)
        await session.refresh(reservation)

        assert quote_record.status == PurchaseQuoteStatus.EXPIRED
        assert reservation.status == ReservationStatus.EXPIRED

        events_result = await session.execute(
            select(PurchaseEvent).where(
                PurchaseEvent.quote_id == quote.quote_id,
                PurchaseEvent.status == PurchaseEventStatus.EXPIRED,
            )
        )
        events = events_result.scalars().all()

        assert len(events) == 1


@pytest.mark.anyio
async def test_cancel_quote_with_expired_reservation_status(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000091",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="cancel-expired-status-001",
        )
        await session.commit()

        quote_record = await session.get(PurchaseQuote, quote.quote_id)
        reservation_result = await session.execute(
            select(PointReservation).where(
                PointReservation.quote_id == quote.quote_id,
            )
        )
        reservation = reservation_result.scalar_one()

        reservation.status = ReservationStatus.EXPIRED
        await session.commit()

        result = await cancel_quote(
            session,
            store_id,
            POSCancelRequest(quote_id=quote.quote_id),
        )

        assert result is True

        await session.commit()
        await session.refresh(quote_record)
        await session.refresh(reservation)

        assert quote_record.status == PurchaseQuoteStatus.EXPIRED
        assert reservation.status == ReservationStatus.EXPIRED

        events_result = await session.execute(
            select(PurchaseEvent).where(
                PurchaseEvent.quote_id == quote.quote_id,
                PurchaseEvent.status == PurchaseEventStatus.EXPIRED,
            )
        )
        events = events_result.scalars().all()

        assert len(events) == 1


@pytest.mark.anyio
async def test_cancel_quote_releases_reservation_idempotently(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000081",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="cancel-quote-test-001",
        )
        await session.commit()

        cancel_payload = POSCancelRequest(
            quote_id=quote.quote_id,
            reason="Клиент отказался от покупки",
        )

        await cancel_quote(session, store_id, cancel_payload)
        await session.commit()

        quote_record = await session.get(PurchaseQuote, quote.quote_id)
        reservation_result = await session.execute(
            select(PointReservation).where(
                PointReservation.quote_id == quote.quote_id,
            )
        )
        reservation = reservation_result.scalar_one()

        assert quote_record.status == PurchaseQuoteStatus.CANCELLED
        assert reservation.status == ReservationStatus.CANCELLED

        await cancel_quote(session, store_id, cancel_payload)
        await session.commit()

        events_result = await session.execute(
            select(PurchaseEvent).where(
                PurchaseEvent.quote_id == quote.quote_id,
                PurchaseEvent.status == PurchaseEventStatus.CANCELLED,
            )
        )
        events = events_result.scalars().all()

        assert len(events) == 1
        assert events[0].reason == "Клиент отказался от покупки"


@pytest.mark.anyio
async def test_cancel_quote_rejects_confirmed_quote(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000082",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="cancel-confirmed-001",
        )
        await session.commit()

        await confirm_quote(
            session,
            store_id,
            POSConfirmRequest(
                quote_id=quote.quote_id,
                external_id="receipt-cancel-confirmed-001",
            ),
        )
        await session.commit()

        with pytest.raises(ApiError) as exc_info:
            await cancel_quote(
                session,
                store_id,
                POSCancelRequest(quote_id=quote.quote_id),
            )

        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "QUOTE_ALREADY_CONFIRMED"


@pytest.mark.anyio
async def test_cancel_quote_rejects_unknown_quote(
    session_factory,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        with pytest.raises(ApiError) as exc_info:
            await cancel_quote(
                session,
                store_id,
                POSCancelRequest(quote_id=uuid.uuid4()),
            )

        assert exc_info.value.status_code == 404
        assert exc_info.value.code == "QUOTE_NOT_FOUND"


@pytest.mark.anyio
async def test_pos_create_quote_endpoint(
    api,
    session_factory,
    entry_level,
):
    async with session_factory() as session:
        user = User(
            phone="+996700000083",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()
        account_id = account.id

    _, api_key, api_secret = await create_pos_store(session_factory)

    body = json.dumps(
        {
            "client_id": str(account_id),
            "items": [
                {
                    "name": "Товар",
                    "quantity": 1,
                    "unit_price": "500.00",
                    "line_total": "500.00",
                }
            ],
            "total_amount": "500.00",
            "purchased_at": datetime.now(UTC).isoformat(),
            "points_to_redeem": 100,
        },
        separators=(",", ":"),
    ).encode("utf-8")

    path = "/api/v1/pos/quote"
    headers = make_pos_headers(
        api_key,
        api_secret,
        body,
        path=path,
    )
    headers["Idempotency-Key"] = str(uuid.uuid4())

    response = await api.post(
        path,
        content=body,
        headers=headers,
    )

    assert response.status_code == 200

    data = response.json()
    assert data["total_amount"] == "500.00"
    assert data["points_to_redeem"] == 100
    assert data["paid_amount"] == "400.00"
    assert data["status"] == "reserved"
    assert "quote_id" in data


@pytest.mark.anyio
async def test_pos_cancel_quote_endpoint(
    api,
    session_factory,
    entry_level,
):
    store_id, api_key, api_secret = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000084",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="http-cancel-quote-001",
        )
        await session.commit()

    body = json.dumps(
        {
            "quote_id": str(quote.quote_id),
            "reason": "Клиент отказался",
        },
        separators=(",", ":"),
    ).encode("utf-8")

    path = "/api/v1/pos/cancel"
    headers = make_pos_headers(
        api_key,
        api_secret,
        body,
        path=path,
    )

    response = await api.post(
        path,
        content=body,
        headers=headers,
    )

    assert response.status_code == 204

    async with session_factory() as session:
        quote_record = await session.get(PurchaseQuote, quote.quote_id)

        reservation_result = await session.execute(
            select(PointReservation).where(
                PointReservation.quote_id == quote.quote_id,
            )
        )
        reservation = reservation_result.scalar_one()

        assert quote_record.status == PurchaseQuoteStatus.CANCELLED
        assert reservation.status == ReservationStatus.CANCELLED


@pytest.mark.anyio
async def test_pos_cancel_expired_quote_endpoint(
    api,
    session_factory,
    entry_level,
):
    store_id, api_key, api_secret = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000090",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="http-cancel-expired-001",
        )
        await session.commit()

        quote_record = await session.get(PurchaseQuote, quote.quote_id)
        reservation_result = await session.execute(
            select(PointReservation).where(
                PointReservation.quote_id == quote.quote_id,
            )
        )
        reservation = reservation_result.scalar_one()

        expired_at = datetime.now(UTC) - timedelta(seconds=1)
        quote_record.expires_at = expired_at
        reservation.expires_at = expired_at
        await session.commit()

    body = json.dumps(
        {"quote_id": str(quote.quote_id)},
        separators=(",", ":"),
    ).encode("utf-8")

    path = "/api/v1/pos/cancel"
    headers = make_pos_headers(
        api_key,
        api_secret,
        body,
        path=path,
    )

    response = await api.post(
        path,
        content=body,
        headers=headers,
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "QUOTE_EXPIRED"

    async with session_factory() as session:
        quote_record = await session.get(PurchaseQuote, quote.quote_id)
        reservation_result = await session.execute(
            select(PointReservation).where(
                PointReservation.quote_id == quote.quote_id,
            )
        )
        reservation = reservation_result.scalar_one()

        assert quote_record.status == PurchaseQuoteStatus.EXPIRED
        assert reservation.status == ReservationStatus.EXPIRED


@pytest.mark.anyio
async def test_pos_confirm_quote_endpoint(
    api,
    session_factory,
    entry_level,
):
    store_id, api_key, api_secret = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000085",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="http-confirm-quote-001",
        )
        await session.commit()

    body = json.dumps(
        {
            "quote_id": str(quote.quote_id),
            "external_id": "http-confirm-receipt-001",
        },
        separators=(",", ":"),
    ).encode("utf-8")

    path = "/api/v1/pos/confirm"
    headers = make_pos_headers(
        api_key,
        api_secret,
        body,
        path=path,
    )

    response = await api.post(
        path,
        content=body,
        headers=headers,
    )

    assert response.status_code == 200

    data = response.json()
    assert data["quote_id"] == str(quote.quote_id)
    assert data["external_id"] == "http-confirm-receipt-001"
    assert data["status"] == "confirmed"
    assert data["total_amount"] == "500.00"
    assert data["paid_amount"] == "400.00"
    assert data["points_redeemed"] == 100

    async with session_factory() as session:
        quote_record = await session.get(PurchaseQuote, quote.quote_id)

        purchase_result = await session.execute(
            select(Purchase).where(
                Purchase.source == "pos",
                Purchase.external_id == "http-confirm-receipt-001",
            )
        )
        purchase = purchase_result.scalar_one()

        assert quote_record.status == PurchaseQuoteStatus.CONFIRMED
        assert purchase.status == PurchaseStatus.CONFIRMED


@pytest.mark.anyio
async def test_pos_confirm_quote_rolls_back_on_confirmation_error(
    api,
    session_factory,
    entry_level,
    monkeypatch,
):
    store_id, api_key, api_secret = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000086",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="http-confirm-rollback-001",
        )
        await session.commit()

        quote_id = quote.quote_id
        account_id = account.id

    async def fail_confirmation(*args, **kwargs):
        raise RuntimeError("Simulated confirmation failure")

    monkeypatch.setattr(
        "app.modules.pos.service.purchases_service.confirm_purchase",
        fail_confirmation,
    )

    body = json.dumps(
        {
            "quote_id": str(quote_id),
            "external_id": "http-confirm-rollback-001",
        },
        separators=(",", ":"),
    ).encode("utf-8")

    path = "/api/v1/pos/confirm"
    headers = make_pos_headers(
        api_key,
        api_secret,
        body,
        path=path,
    )

    transport = httpx.ASGITransport(
        app=app,
        raise_app_exceptions=False,
    )

    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"X-Device-Id": "6f1c2b0e-4f1a-4c39-9a57-0b8f3d1e2a11"},
    ) as client:
        response = await client.post(
            path,
            content=body,
            headers=headers,
        )

    assert response.status_code == 500

    async with session_factory() as session:
        quote_record = await session.get(PurchaseQuote, quote_id)
        reservation_result = await session.execute(
            select(PointReservation).where(
                PointReservation.quote_id == quote_id,
            )
        )
        reservation = reservation_result.scalar_one()

        account_record = await session.get(BonusAccount, account_id)

        purchase_result = await session.execute(
            select(Purchase).where(
                Purchase.source == "pos",
                Purchase.external_id == "http-confirm-rollback-001",
            )
        )

        event_result = await session.execute(
            select(PurchaseEvent).where(
                PurchaseEvent.quote_id == quote_id,
            )
        )
        events = event_result.scalars().all()

        transaction_result = await session.execute(
            select(BonusTransaction).where(
                BonusTransaction.account_id == account_id,
            )
        )
        transactions = transaction_result.scalars().all()

        assert quote_record.status == PurchaseQuoteStatus.RESERVED
        assert reservation.status == ReservationStatus.ACTIVE
        assert account_record.balance == 300
        assert purchase_result.scalar_one_or_none() is None
        assert len(events) == 1
        assert events[0].status == PurchaseEventStatus.RESERVED
        assert transactions == []


@pytest.mark.anyio
async def test_pos_refund_endpoint_is_idempotent(api, session_factory, entry_level):
    store_id, api_key, api_secret = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000099",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="http-refund-quote-001",
        )
        await session.commit()

        purchase = await confirm_quote(
            session,
            store_id,
            POSConfirmRequest(
                quote_id=quote.quote_id,
                external_id="http-refund-purchase-001",
            ),
        )
        await session.commit()

        purchase_id = purchase.id
        account_id = account.id

    payload = {
        "purchase_id": str(purchase_id),
        "refund_external_id": "http-refund-001",
        "amount": "250.00",
        "reason": "Частичный возврат",
    }
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    path = "/api/v1/pos/refund"

    first_response = await api.post(
        path,
        content=body,
        headers=make_pos_headers(api_key, api_secret, body, path=path),
    )

    assert first_response.status_code == 200
    first_data = first_response.json()
    assert first_data["purchase_id"] == str(purchase_id)
    assert first_data["refund_external_id"] == "http-refund-001"
    assert first_data["amount"] == "250.00"
    assert first_data["total_refunded"] == "250.00"
    assert first_data["purchase_status"] == "confirmed"

    second_response = await api.post(
        path,
        content=body,
        headers=make_pos_headers(api_key, api_secret, body, path=path),
    )

    assert second_response.status_code == 200
    second_data = second_response.json()
    assert second_data["refund_id"] == first_data["refund_id"]
    assert second_data["total_refunded"] == "250.00"

    async with session_factory() as session:
        account_result = await session.execute(
            select(BonusAccount).where(BonusAccount.id == account_id)
        )
        account = account_result.scalar_one()

        transactions_result = await session.execute(
            select(BonusTransaction).where(
                BonusTransaction.refund_id == uuid.UUID(first_data["refund_id"])
            )
        )
        refund_transactions = transactions_result.scalars().all()

        assert account.balance == 256
        assert len(refund_transactions) == 2
        assert {transaction.amount for transaction in refund_transactions} == {50, -6}


@pytest.mark.anyio
async def test_refund_purchase_rejects_another_store(session_factory, entry_level):
    first_store_id, _, _ = await create_pos_store(
        session_factory,
        name="First Store",
        api_key="first-store-key",
        api_secret="first-store-secret",
    )
    second_store_id, _, _ = await create_pos_store(
        session_factory,
        name="Second Store",
        api_key="second-store-key",
        api_secret="second-store-secret",
    )

    async with session_factory() as session:
        user = User(
            phone="+996700000098",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            first_store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="foreign-store-refund-001",
        )
        await session.commit()

        purchase = await confirm_quote(
            session,
            first_store_id,
            POSConfirmRequest(
                quote_id=quote.quote_id,
                external_id="foreign-store-purchase-001",
            ),
        )
        await session.commit()

        with pytest.raises(ApiError) as exc_info:
            await refund_purchase(
                session,
                second_store_id,
                refund_external_id="foreign-store-refund-attempt-001",
                amount=Decimal("250.00"),
                purchase_id=purchase.id,
            )

        assert exc_info.value.status_code == 404
        assert exc_info.value.code == "PURCHASE_NOT_FOUND"

        await session.rollback()
        await session.refresh(account)
        assert account.balance == 212


@pytest.mark.anyio
async def test_refund_purchase_rejects_amount_exceeding_purchase_total(
    session_factory,
    entry_level,
):
    store_id, _, _ = await create_pos_store(session_factory)

    async with session_factory() as session:
        user = User(
            phone="+996700000097",
            name="Тестовый клиент",
            birth_date=date(2000, 1, 1),
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=300,
            accumulated_total=Decimal("1000.00"),
        )
        session.add(account)
        await session.commit()

        quote = await create_quote(
            session,
            store_id,
            make_quote_payload(account.id, points_to_redeem=100),
            idempotency_key="refund-exceed-test-001",
        )
        await session.commit()

        purchase = await confirm_quote(
            session,
            store_id,
            POSConfirmRequest(
                quote_id=quote.quote_id,
                external_id="refund-exceed-purchase-001",
            ),
        )
        await session.commit()

        with pytest.raises(ApiError) as exc_info:
            await refund_purchase(
                session,
                store_id,
                refund_external_id="refund-exceed-001",
                amount=Decimal("600.00"),
                purchase_id=purchase.id,
            )

        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "REFUND_AMOUNT_EXCEEDED"

        await session.rollback()
        await session.refresh(account)
        await session.refresh(purchase)

        assert account.balance == 212
        assert purchase.status == PurchaseStatus.CONFIRMED

        refunds_result = await session.execute(
            select(PurchaseRefund).where(PurchaseRefund.purchase_id == purchase.id)
        )
        assert refunds_result.scalars().all() == []
