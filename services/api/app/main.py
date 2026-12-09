import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from app.api import api_router
from app.core.errors import register_error_handlers
from app.core.redis import create_redis_client
from app.modules.pos.repository import create_request_log

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    redis = create_redis_client()
    app.state.redis = redis

    try:
        yield
    finally:
        await redis.aclose()


app = FastAPI(
    title="Kumurska API",
    version="0.1.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def audit_pos_requests(request: Request, call_next):
    if request.url.path != "/api/v1/pos" and not request.url.path.startswith("/api/v1/pos/"):
        return await call_next(request)

    try:
        response = await call_next(request)
        status_code = response.status_code
    except Exception:
        status_code = 500
        await _save_pos_audit(request, status_code)
        raise

    await _save_pos_audit(request, status_code)
    return response


def _get_terminal_id(request: Request) -> str | None:
    terminal_id = request.headers.get("X-Terminal-Id")

    if terminal_id is None:
        return None

    terminal_id = terminal_id.strip()

    if not terminal_id or len(terminal_id) > 100 or not terminal_id.isprintable():
        return None

    return terminal_id


async def _save_pos_audit(request: Request, status_code: int) -> None:
    try:
        await create_request_log(
            store_id=getattr(request.state, "pos_store_id", None),
            terminal_id=_get_terminal_id(request),
            method=request.method,
            path=request.url.path,
            status_code=status_code,
            result="success" if status_code < 400 else "failure",
            failure_reason=None if status_code < 400 else f"HTTP_{status_code}",
            session_factory=getattr(
                request.app.state,
                "pos_audit_session_factory",
                None,
            ),
        )
    except Exception:
        logger.exception("Failed to save POS request audit")


register_error_handlers(app)
app.include_router(api_router)


@app.get("/health", tags=["system"])
async def health() -> dict[str, str]:
    return {"status": "ok"}
