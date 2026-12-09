import secrets
from datetime import UTC, datetime

from app.core.config import settings

if settings.app_env != "dev":
    raise SystemExit("Seed script разрешён только в dev-окружении.")

from sqlalchemy import select

from app.core.database import SessionLocal, engine
from app.modules.content.models import (
    LegalDocument,
    LegalDocumentStatus,
    LegalDocumentType,
)
from app.modules.stores.models import Store, StoreStatus
from app.modules.stores.security import encrypt_api_secret


async def seed_documents() -> None:
    documents = [
        {
            "type": LegalDocumentType.TERMS,
            "version": 1,
            "title": "Условия бонусной программы (Черновик)",
            "content": (
                "Черновик. Временный текст для разработки. "
                "Не является действующим юридическим документом."
            ),
        },
        {
            "type": LegalDocumentType.PRIVACY,
            "version": 1,
            "title": "Политика конфиденциальности (Черновик)",
            "content": (
                "Черновик. Временный текст для разработки. "
                "Не является действующим юридическим документом."
            ),
        },
    ]

    async with SessionLocal() as session:
        async with session.begin():
            for data in documents:
                query = select(LegalDocument).where(
                    LegalDocument.type == data["type"],
                    LegalDocument.version == data["version"],
                )
                existing = await session.scalar(query)

                if existing is not None:
                    print(f"Документ {data['type'].value} уже существует. Пропускаем.")
                    continue

                document = LegalDocument(
                    **data,
                    status=LegalDocumentStatus.PUBLISHED,
                    published_at=datetime.now(UTC),
                )
                session.add(document)

                print(f"Добавлен документ: {data['type'].value}")


async def seed_stores() -> None:
    credentials = None

    async with SessionLocal() as session:
        async with session.begin():
            query = select(Store).where(
                Store.name == "Kumurska Demo Store",
            )
            existing = await session.scalar(query)

            if existing is not None:
                print("Демонстрационный магазин уже существует. Пропускаем.")
                return

            api_key = secrets.token_hex(32)
            api_secret = secrets.token_urlsafe(48)

            store = Store(
                name="Kumurska Demo Store",
                city="Bishkek",
                address="Development environment",
                status=StoreStatus.ACTIVE,
                api_key=api_key,
                api_secret_encrypted=encrypt_api_secret(api_secret),
            )

            session.add(store)
            credentials = (api_key, api_secret)

    if credentials is not None:
        print("\nСоздан демонстрационный магазин!")
        print(f"POS API Key: {credentials[0]}")
        print(f"POS API Secret: {credentials[1]}")
        print("Сохрани эти данные: секрет повторно не выводится.")


async def main() -> None:
    try:
        await seed_documents()
        await seed_stores()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
