from collections.abc import AsyncIterator

from fastapi import Request
from redis.asyncio import Redis

from app.core.config import settings


def create_redis_client() -> Redis:
    return Redis.from_url(
        settings.redis_url,
        decode_responses=True,
    )


async def get_redis(request: Request) -> AsyncIterator[Redis]:
    yield request.app.state.redis
