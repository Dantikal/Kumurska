from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database import SessionLocal
from app.modules.pos.models import POSRequestLog


async def create_request_log(
    *,
    store_id: UUID | None,
    terminal_id: str | None,
    method: str,
    path: str,
    status_code: int,
    result: str,
    failure_reason: str | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    """Сохранить аудит POS-запроса в отдельной транзакции."""
    factory = session_factory or SessionLocal

    async with factory() as session:
        session.add(
            POSRequestLog(
                store_id=store_id,
                terminal_id=terminal_id,
                method=method,
                path=path,
                status_code=status_code,
                result=result,
                failure_reason=failure_reason,
            )
        )
        await session.commit()
