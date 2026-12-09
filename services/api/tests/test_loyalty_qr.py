import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import jwt
import pytest

from app.core.config import settings
from app.main import app
from app.modules.auth.dependencies import get_current_user
from app.modules.loyalty.models import BonusAccount
from app.modules.loyalty.qr import (
    QR_TOKEN_TYPE,
    QRClaims,
    consume_qr_token,
    create_qr_token,
    get_qr_remaining_ttl,
    verify_qr_token,
)
from app.modules.users.models import User


class FakeRedis:
    def __init__(self):
        self.storage = {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.storage:
            return None

        self.storage[key] = value
        return True


def test_create_and_verify_qr_token():
    account_id = uuid.uuid4()

    token = create_qr_token(account_id)
    claims = verify_qr_token(token)

    assert claims.account_id == account_id
    assert claims.token_id
    assert claims.expires_at > int(datetime.now(UTC).timestamp())


def test_verify_qr_token_with_invalid_signature():
    account_id = uuid.uuid4()
    token = jwt.encode(
        {
            "sub": str(account_id),
            "type": QR_TOKEN_TYPE,
            "iat": datetime.now(UTC),
            "exp": datetime.now(UTC) + timedelta(minutes=1),
            "jti": uuid.uuid4().hex,
        },
        "another-secret-that-is-long-enough-for-hmac",
        algorithm="HS256",
    )

    with pytest.raises(ValueError, match="Invalid or expired QR token"):
        verify_qr_token(token)


def test_verify_expired_qr_token():
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": str(uuid.uuid4()),
            "type": QR_TOKEN_TYPE,
            "iat": now - timedelta(minutes=2),
            "exp": now - timedelta(minutes=1),
            "jti": uuid.uuid4().hex,
        },
        settings.qr_secret,
        algorithm="HS256",
    )

    with pytest.raises(ValueError, match="Invalid or expired QR token"):
        verify_qr_token(token)


def test_verify_qr_token_with_wrong_type():
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": str(uuid.uuid4()),
            "type": "access",
            "iat": now,
            "exp": now + timedelta(minutes=1),
            "jti": uuid.uuid4().hex,
        },
        settings.qr_secret,
        algorithm="HS256",
    )

    with pytest.raises(ValueError, match="Invalid or expired QR token"):
        verify_qr_token(token)


def test_verify_qr_token_with_invalid_account_id():
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": "not-a-uuid",
            "type": QR_TOKEN_TYPE,
            "iat": now,
            "exp": now + timedelta(minutes=1),
            "jti": uuid.uuid4().hex,
        },
        settings.qr_secret,
        algorithm="HS256",
    )

    with pytest.raises(ValueError, match="Invalid or expired QR token"):
        verify_qr_token(token)


@pytest.mark.parametrize(
    ("claim", "value"),
    [
        ("jti", "not-a-uuid"),
        ("jti", 123),
        ("exp", True),
        ("exp", "not-a-timestamp"),
        ("exp", 123.5),
    ],
)
def test_verify_qr_token_with_invalid_claim(claim, value):
    now = datetime.now(UTC)
    payload = {
        "sub": str(uuid.uuid4()),
        "type": QR_TOKEN_TYPE,
        "iat": now,
        "exp": now + timedelta(minutes=1),
        "jti": uuid.uuid4().hex,
    }
    payload[claim] = value

    token = jwt.encode(
        payload,
        settings.qr_secret,
        algorithm="HS256",
    )

    with pytest.raises(ValueError, match="Invalid or expired QR token"):
        verify_qr_token(token)


@pytest.mark.anyio
async def test_get_my_qr(api, session_factory, entry_level):
    async with session_factory() as session:
        user = User(
            phone="+996700000011",
            name="Test QR User",
            birth_date=date(1995, 1, 1),
            password_hash=None,
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=1240,
            accumulated_total=Decimal("2480.00"),
        )
        session.add(account)
        await session.commit()

    async def override_get_current_user() -> User:
        return user

    app.dependency_overrides[get_current_user] = override_get_current_user

    try:
        response = await api.get("/api/v1/loyalty/qr")

        assert response.status_code == 200

        data = response.json()
        assert "token" in data

        claims = verify_qr_token(data["token"])
        assert claims.account_id == account.id
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.anyio
async def test_get_my_qr_without_bonus_account(api, session_factory):
    async with session_factory() as session:
        user = User(
            phone="+996700000012",
            name="User Without Account",
            birth_date=date(1995, 1, 1),
            password_hash=None,
        )
        session.add(user)
        await session.commit()

    async def override_get_current_user() -> User:
        return user

    app.dependency_overrides[get_current_user] = override_get_current_user

    try:
        response = await api.get("/api/v1/loyalty/qr")

        assert response.status_code == 404
        assert response.json()["error"]["code"] == "BONUS_ACCOUNT_NOT_FOUND"
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.anyio
async def test_get_my_qr_without_authentication(api):
    response = await api.get("/api/v1/loyalty/qr")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "NOT_AUTHENTICATED"


def test_get_qr_remaining_ttl():
    claims = QRClaims(
        account_id=uuid.uuid4(),
        token_id=uuid.uuid4().hex,
        expires_at=int(datetime.now(UTC).timestamp()) + 60,
    )

    assert 1 <= get_qr_remaining_ttl(claims) <= 60


def test_get_qr_remaining_ttl_for_expired_token():
    claims = QRClaims(
        account_id=uuid.uuid4(),
        token_id=uuid.uuid4().hex,
        expires_at=int(datetime.now(UTC).timestamp()) - 10,
    )

    assert get_qr_remaining_ttl(claims) == 0


@pytest.mark.anyio
async def test_consume_qr_token_first_time():
    redis = FakeRedis()
    claims = QRClaims(
        account_id=uuid.uuid4(),
        token_id=uuid.uuid4().hex,
        expires_at=int(datetime.now(UTC).timestamp()) + 60,
    )

    result = await consume_qr_token(redis, claims)

    assert result is True
    assert f"qr:used:{claims.token_id}" in redis.storage


@pytest.mark.anyio
async def test_consume_qr_token_rejects_reuse():
    redis = FakeRedis()
    claims = QRClaims(
        account_id=uuid.uuid4(),
        token_id=uuid.uuid4().hex,
        expires_at=int(datetime.now(UTC).timestamp()) + 60,
    )

    first_result = await consume_qr_token(redis, claims)
    second_result = await consume_qr_token(redis, claims)

    assert first_result is True
    assert second_result is False


@pytest.mark.anyio
async def test_consume_expired_qr_token():
    redis = FakeRedis()
    claims = QRClaims(
        account_id=uuid.uuid4(),
        token_id=uuid.uuid4().hex,
        expires_at=int(datetime.now(UTC).timestamp()) - 10,
    )

    result = await consume_qr_token(redis, claims)

    assert result is False
    assert redis.storage == {}
