import asyncio
import hashlib
import hmac
import json
import time
import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.errors import ApiError
from app.main import app
from app.modules.loyalty.models import BonusAccount
from app.modules.loyalty.qr import create_qr_token
from app.modules.pos.models import POSRequestLog
from app.modules.pos.service import (
    identify_client,
    identify_client_by_qr,
    mask_name,
)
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


def make_pos_headers(api_key, api_secret, body, nonce=None):
    timestamp = str(int(time.time()))
    nonce = nonce or uuid.uuid4().hex

    path = "/api/v1/pos/identify"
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
