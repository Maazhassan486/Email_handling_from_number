"""
app/main.py
FastAPI application factory and startup.
"""
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import get_settings
from app.core.logging_setup import setup_logging, setup_sentry
from app.models.database import create_all_tables
from app.routers import calls, registration, auth, menu

settings = get_settings()


# ── Lifespan (startup / shutdown) ─────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    setup_sentry()

    # Create DB tables on startup (idempotent)
    await create_all_tables()

    import logging
    logger = logging.getLogger(__name__)
    logger.info(f"Voice Email Assistant starting — ENV={settings.ENV}")
    logger.info(f"Base URL: {settings.BASE_URL}")

    yield

    # Shutdown
    from app.core.redis_client import _redis_client
    if _redis_client:
        await _redis_client.aclose()
    logger.info("Voice Email Assistant stopped.")


# ── App factory ───────────────────────────────────────────────────────────────
def create_app() -> FastAPI:
    app = FastAPI(
        title="Voice-AI Email Assistant",
        description="Phone-only email client powered by Twilio + Groq + Zoho",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs" if settings.ENV != "production" else None,
        redoc_url=None,
    )

    # CORS (only needed if you build an admin dashboard later)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"] if settings.ENV == "development" else [],
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )

    # ── Register routers ──────────────────────────────────────────────────────
    app.include_router(calls.router)
    app.include_router(registration.router)
    app.include_router(auth.router)
    app.include_router(menu.router)

    return app


app = create_app()


# ── Run directly ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "app.main:app",
        host=settings.APP_HOST,
        port=settings.APP_PORT,
        reload=(settings.ENV == "development"),
        log_level="info",
    )
