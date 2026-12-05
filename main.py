import asyncio
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.sessions import SessionMiddleware

import app.models.user
from app.core.db import AsyncSessionLocal, engine, get_db
from app.core.logger import setup_logger
from app.core.middlewares.exception_handlers import register_exception_handlers
from app.core.middlewares.middleware import register_middlewares
from app.core.middlewares.notes_security import NotesSecurityMiddleware
from app.core.middlewares.rate_limit import cleanup_expired_buckets, rate_limit
from app.core.notes_schema import NotesSchemaError, assert_notes_schema
from app.core.settings import settings
from app.routes.account import account_router
from app.routes.auth import auth_router
from app.routes.dashboard import dash_router
from app.routes.notes import notes_router
from app.routes.page import page_router
from app.routes.project import project_router
from app.routes.resend_email import email_router
from app.routes.subscription import user_router
from app.services.blacklist import cleanup_expired
from app.services.notes_worker import notes_worker_loop

log = setup_logger()


async def _cleanup_loop():
    while True:
        try:
            async with AsyncSessionLocal() as db:
                tokens_deleted = await cleanup_expired(db)
                buckets_deleted = await cleanup_expired_buckets(db)
            if tokens_deleted or buckets_deleted:
                log.info(
                    f"🧹 Cleanup: removed {tokens_deleted} expired auth_tokens, "
                    f"{buckets_deleted} stale rate_limit_buckets."
                )
        except Exception as e:
            log.warning(f"⚠️ Cleanup task skipped or failed: {e}")

        await asyncio.sleep(settings.CLEANUP_INTERVAL_SECONDS)


def start_cleanup_task():
    """Starts the background loop, returns a function to cancel it on shutdown."""
    task = asyncio.create_task(_cleanup_loop())
    return task.cancel


async def verify_services() -> bool:
    """Read-only startup verification; schema changes require explicit review."""
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
            await connection.run_sync(assert_notes_schema)
        log.info("Database and notes schema are ready.")
        return True
    except NotesSchemaError as exc:
        log.error("{}", exc)
        if settings.ENV != "development":
            raise
    except Exception as exc:
        log.error(
            "Database verification failed ({}). Check connectivity and run the read-only schema check.",
            type(exc).__name__,
        )
        if settings.ENV != "development":
            raise
    return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("🚀 Starting up...")
    ready = await verify_services()
    app.state.notes_ready = ready
    stop = asyncio.Event()
    tasks = []
    if ready:
        tasks.append(asyncio.create_task(_cleanup_loop()))
        if settings.NOTES_WORKER_ENABLED:
            tasks.append(asyncio.create_task(notes_worker_loop(stop)))
    try:
        yield
    finally:
        log.info("🛑 Shutting down...")
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await engine.dispose()


# Disable docs in production
docs_url = None if settings.ENV == "production" else "/docs"
redoc_url = None if settings.ENV == "production" else "/redoc"

# Technical abuse throttles are independent of Paddle plan allowances and of
# the frequent autosave/status requests. Scope these to a signed-in user so
# students on the same campus network do not share an AI request bucket.
_notes_limits = {
    "generate": rate_limit(
        settings.NOTES_GENERATE_PER_MINUTE, key_prefix="notes-generate", per_user=True
    ),
    "chat": rate_limit(
        settings.NOTES_CHAT_PER_MINUTE, key_prefix="notes-chat", per_user=True
    ),
    "images": rate_limit(
        settings.NOTES_UPLOAD_PER_MINUTE, key_prefix="notes-upload", per_user=True
    ),
    "retry-source": rate_limit(
        settings.NOTES_UPLOAD_PER_MINUTE, key_prefix="notes-source", per_user=True
    ),
}


async def notes_operation_limit(
    request: Request, db: Annotated[AsyncSession, Depends(get_db)]
):
    if request.method != "POST" or not request.url.path.startswith("/notes"):
        return
    operation = request.url.path.rstrip("/").rsplit("/", 1)[-1]
    limiter = _notes_limits.get("images" if operation == "notes" else operation)
    if limiter:
        await limiter(request, db)


app = FastAPI(
    lifespan=lifespan,
    docs_url=docs_url,
    redoc_url=redoc_url,
    title="Ytnotes — AI Study Workspace",
    debug=(settings.ENV == "development"),
    dependencies=[
        Depends(rate_limit(limit=100, window_seconds=60, per_user=True)),
        Depends(notes_operation_limit),
    ],
)

# Register exception handlers
register_exception_handlers(app)

# Add rate limiting


app.add_middleware(NotesSecurityMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.SESSION_SECRET,
    https_only=settings.SECURE_COOKIES,
    same_site="lax",
)

app.include_router(router=auth_router)
app.include_router(router=page_router)
app.include_router(router=user_router)
app.include_router(router=account_router)
app.include_router(router=project_router)
app.include_router(router=dash_router)
app.include_router(router=email_router)
app.include_router(router=notes_router)
app.mount("/static", StaticFiles(directory="app/static"), name="static")


# register your moved middlewares
register_middlewares(app)


@app.get("/health")
async def health_check() -> Response:
    return Response(status_code=200, content="OK")
