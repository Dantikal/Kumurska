from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.stores.models import Store


async def get_store_by_api_key(
    session: AsyncSession,
    api_key: str,
) -> Store | None:
    """Найти магазин по публичному POS API key."""
    stmt = select(Store).where(Store.api_key == api_key)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()
