from datetime import date
from decimal import Decimal

import pytest

from app.main import app
from app.modules.auth.dependencies import get_current_user
from app.modules.loyalty import repository
from app.modules.loyalty.models import AccountStatus, BonusAccount
from app.modules.users.models import User, UserStatus


@pytest.mark.anyio
async def test_get_my_loyalty_account(api, session_factory, entry_level):
    async with session_factory() as session:
        user = User(
            phone="+996700000010",
            name="Test Loyalty User",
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
        await session.refresh(user)

    async def override_get_current_user() -> User:
        return user

    app.dependency_overrides[get_current_user] = override_get_current_user

    try:
        response = await api.get("/api/v1/loyalty/account")

        assert response.status_code == 200

        data = response.json()
        assert data["user_id"] == str(user.id)
        assert data["level_id"] == str(entry_level.id)
        assert data["level_name"] == entry_level.name
        assert data["cashback_percent"] == str(entry_level.cashback_percent)
        assert data["balance"] == 1240
        assert data["status"] == "active"
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.anyio
async def test_get_account_for_pos(session_factory, entry_level):
    async with session_factory() as session:
        user = User(
            phone="+996700000011",
            name="Айгерим Садыкова",
            birth_date=date(1995, 1, 1),
            password_hash=None,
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

        result = await repository.get_account_for_pos(session, account.id)

        assert result is not None
        found_account, found_level, found_user = result

        assert found_account.id == account.id
        assert found_account.balance == 500
        assert found_level.name == entry_level.name
        assert found_user.name == "Айгерим Садыкова"


@pytest.mark.anyio
async def test_get_account_for_pos_rejects_closed_account(session_factory, entry_level):
    async with session_factory() as session:
        user = User(
            phone="+996700000012",
            name="Айгерим Садыкова",
            birth_date=date(1995, 1, 1),
            password_hash=None,
        )
        session.add(user)
        await session.flush()

        account = BonusAccount(
            user_id=user.id,
            level_id=entry_level.id,
            balance=500,
            accumulated_total=Decimal("1000.00"),
            status=AccountStatus.CLOSED,
        )
        session.add(account)
        await session.commit()

        result = await repository.get_account_for_pos(session, account.id)

        assert result is None


@pytest.mark.anyio
async def test_get_account_for_pos_rejects_blocked_user(session_factory, entry_level):
    async with session_factory() as session:
        user = User(
            phone="+996700000013",
            name="Айгерим Садыкова",
            birth_date=date(1995, 1, 1),
            password_hash=None,
            status=UserStatus.BLOCKED,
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

        result = await repository.get_account_for_pos(session, account.id)

        assert result is None


@pytest.mark.anyio
async def test_get_account_for_pos_rejects_deleted_user(session_factory, entry_level):
    async with session_factory() as session:
        user = User(
            phone="+996700000014",
            name="Айгерим Садыкова",
            birth_date=date(1995, 1, 1),
            password_hash=None,
            status=UserStatus.DELETED,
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

        result = await repository.get_account_for_pos(session, account.id)

        assert result is None
