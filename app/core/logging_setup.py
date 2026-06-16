"""
app/core/logging_setup.py
Structured logging to CloudWatch + call event persistence.
"""
import json
import logging
import logging.config
from datetime import datetime
from typing import Optional
import uuid

import sentry_sdk
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration

from app.core.config import get_settings

settings = get_settings()


def setup_logging():
    """Configure Python logging. CloudWatch picks up stdout in ECS."""
    logging.config.dictConfig({
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "json": {
                "()": "logging.Formatter",
                "fmt": '{"time":"%(asctime)s","level":"%(levelname)s","name":"%(name)s","message":%(message)s}',
            },
            "simple": {
                "format": "%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
            },
        },
        "handlers": {
            "console": {
                "class": "logging.StreamHandler",
                "formatter": "simple" if settings.ENV == "development" else "json",
            },
        },
        "root": {
            "handlers": ["console"],
            "level": "INFO",
        },
        "loggers": {
            "call_events": {"handlers": ["console"], "level": "INFO", "propagate": False},
            "uvicorn.access": {"handlers": ["console"], "level": "WARNING"},
        },
    })


def setup_sentry():
    if settings.SENTRY_DSN:
        sentry_sdk.init(
            dsn=settings.SENTRY_DSN,
            integrations=[FastApiIntegration(), SqlalchemyIntegration()],
            traces_sample_rate=0.2,
            environment=settings.ENV,
        )


# ── Call event logger (writes to structured log + DB) ────────────────────────
event_logger = logging.getLogger("call_events")


def log_event(
    call_sid: str,
    event_type: str,
    user_id: Optional[str] = None,
    payload: Optional[dict] = None,
) -> dict:
    """
    Log a call event to structured log output (→ CloudWatch).
    Also returns the dict so callers can persist it to DB.

    SECURITY: Never pass raw PINs, tokens, or full email bodies in payload.
    """
    entry = {
        "timestamp": datetime.utcnow().isoformat(),
        "call_sid": call_sid,
        "event_type": event_type,
        "user_id": str(user_id) if user_id else None,
        "payload": payload or {},
    }
    event_logger.info(json.dumps(entry))
    return entry


async def persist_call_event(db, call_sid: str, event_type: str,
                              user_id=None, payload: dict = None):
    """
    Write event to call_events table AND structured log.
    Import here to avoid circular imports.
    """
    from app.models.database import CallEvent
    from sqlalchemy import insert

    entry = log_event(call_sid, event_type, user_id, payload)

    event = CallEvent(
        id=uuid.uuid4(),
        call_sid=call_sid,
        event_type=event_type,
        user_id=user_id,
        payload=payload or {},
    )
    db.add(event)
    await db.commit()
