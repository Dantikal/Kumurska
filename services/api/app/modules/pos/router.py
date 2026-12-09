from fastapi import APIRouter, Depends
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.redis import get_redis
from app.modules.pos.dependencies import get_authenticated_store
from app.modules.pos.schemas import POSClientRead, POSIdentifyRequest
from app.modules.pos.service import identify_client_by_qr
from app.modules.stores.models import Store

router = APIRouter(prefix="/pos", tags=["pos"])


@router.post("/identify", response_model=POSClientRead)
async def identify_pos_client(
    payload: POSIdentifyRequest,
    _store: Store = Depends(get_authenticated_store),
    session: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> POSClientRead:
    """Идентифицировать клиента по одноразовому QR-коду."""
    return await identify_client_by_qr(session, redis, payload.qr_token)
