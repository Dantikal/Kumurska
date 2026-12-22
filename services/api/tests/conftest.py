import asyncio
import os
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app import models  # noqa: F401  — регистрирует все таблицы
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.redis import get_redis
from app.integrations.sms import FakeSmsProvider, get_sms_provider
from app.main import app
from app.modules.content.models import (
    LegalDocument,
    LegalDocumentStatus,
    LegalDocumentType,
)
from app.modules.loyalty.models import LoyaltyLevel

# Безопасная длина JWT-ключа для тестового окружения.
settings.jwt_secret = "kumurska-test-jwt-secret-minimum-32-bytes"

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://kumurska:kumurska@localhost:5433/kumurska_test",
)

# X-Device-Id, который тестовый клиент шлёт по умолчанию
DEVICE_ID = "6f1c2b0e-4f1a-4c39-9a57-0b8f3d1e2a11"


class FakeRedis:
    def __init__(self):
        self.storage = {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.storage:
            return None

        self.storage[key] = value
        return True


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# --- база данных ----------------------------------------------------------------


def _make_engine() -> AsyncEngine:
    # NullPool: соединения не переживают event loop теста
    return create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)


async def _recreate_schema() -> None:
    engine = _make_engine()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
    finally:
        await engine.dispose()


@pytest.fixture(scope="session")
def _test_schema() -> None:
    """Пересоздаёт схему в тестовой базе один раз за сессию.

    Локально без PostgreSQL тесты с базой пропускаются, в CI — падают.
    """
    try:
        asyncio.run(_recreate_schema())
    except (OSError, ConnectionError) as exc:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"Нет тестовой базы {TEST_DATABASE_URL}: {exc}")


@pytest.fixture
async def db_engine(_test_schema: None) -> AsyncIterator[AsyncEngine]:
    engine = _make_engine()
    yield engine
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {tables} CASCADE"))
    await engine.dispose()


@pytest.fixture
def session_factory(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(db_engine, expire_on_commit=False)


@pytest.fixture
async def entry_level(
    session_factory: async_sessionmaker[AsyncSession],
) -> LoyaltyLevel:
    """Начальный уровень для тестов."""
    async with session_factory() as session:
        level = LoyaltyLevel(
            name="Базовый",
            cashback_percent=Decimal("3.00"),
            threshold=Decimal("0"),
            effective_from=datetime(2026, 1, 1, tzinfo=UTC),
        )
        session.add(level)
        await session.commit()
        return level


@pytest.fixture
async def published_legal_documents(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Создаёт опубликованные terms и privacy для auth-тестов."""
    async with session_factory() as session:
        now = datetime.now(UTC)
        session.add_all(
            [
                LegalDocument(
                    type=LegalDocumentType.TERMS,
                    version=1,
                    title="Условия бонусной программы",
                    content="Тестовые условия программы",
                    status=LegalDocumentStatus.PUBLISHED,
                    published_at=now,
                ),
                LegalDocument(
                    type=LegalDocumentType.PRIVACY,
                    version=1,
                    title="Политика конфиденциальности",
                    content="Тестовая политика конфиденциальности",
                    status=LegalDocumentStatus.PUBLISHED,
                    published_at=now,
                ),
            ]
        )
        await session.commit()


@pytest.fixture
def sms() -> FakeSmsProvider:
    return FakeSmsProvider()


@pytest.fixture
async def api(
    session_factory: async_sessionmaker[AsyncSession], sms: FakeSmsProvider
) -> AsyncIterator[httpx.AsyncClient]:
    async def override_get_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    fake_redis = FakeRedis()
    app.dependency_overrides[get_redis] = lambda: fake_redis
    app.state.pos_audit_session_factory = session_factory
    app.dependency_overrides[get_sms_provider] = lambda: sms

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            headers={"X-Device-Id": DEVICE_ID},
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        del app.state.pos_audit_session_factory


@pytest.fixture(autouse=True)
def _clear_overrides() -> Iterator[None]:
    yield
    app.dependency_overrides.clear()
