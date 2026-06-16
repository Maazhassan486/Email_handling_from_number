"""
app/core/redis_client.py
Async Redis client + call session helpers.
All call state lives here — keyed by CallSid — so any container can serve any call.
"""
import json
import logging
from typing import Optional

import redis.asyncio as aioredis

from app.core.config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)

# ── Singleton async Redis pool ────────────────────────────────────────────────
_redis_client: Optional[aioredis.Redis] = None


async def get_redis() -> aioredis.Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = aioredis.from_url(
            settings.REDIS_URL,
            encoding="utf-8",
            decode_responses=True,
            max_connections=50,
        )
    return _redis_client


# ── Session TTL ───────────────────────────────────────────────────────────────
SESSION_TTL = 1800  # 30 minutes — refreshed on every interaction


# ── Session helpers ───────────────────────────────────────────────────────────
async def create_session(call_sid: str, data: dict) -> None:
    """Create a new call session in Redis."""
    r = await get_redis()
    await r.setex(f"session:{call_sid}", SESSION_TTL, json.dumps(data))


async def get_session(call_sid: str) -> Optional[dict]:
    """Retrieve call session. Returns None if not found or expired."""
    r = await get_redis()
    raw = await r.get(f"session:{call_sid}")
    if raw is None:
        return None
    return json.loads(raw)


async def update_session(call_sid: str, updates: dict) -> Optional[dict]:
    """Merge updates into existing session and reset TTL."""
    r = await get_redis()
    existing = await get_session(call_sid)
    if existing is None:
        return None
    existing.update(updates)
    await r.setex(f"session:{call_sid}", SESSION_TTL, json.dumps(existing))
    return existing


async def delete_session(call_sid: str) -> None:
    """Remove session (call ended)."""
    r = await get_redis()
    await r.delete(f"session:{call_sid}")


async def refresh_session_ttl(call_sid: str) -> None:
    """Reset the TTL without changing data."""
    r = await get_redis()
    await r.expire(f"session:{call_sid}", SESSION_TTL)


# ── PIN reset OTP ─────────────────────────────────────────────────────────────
PIN_RESET_TTL = 600  # 10 minutes


async def store_pin_reset_otp(phone_number: str, otp: str) -> None:
    r = await get_redis()
    await r.setex(f"pin_reset:{phone_number}", PIN_RESET_TTL, otp)


async def get_pin_reset_otp(phone_number: str) -> Optional[str]:
    r = await get_redis()
    return await r.get(f"pin_reset:{phone_number}")


async def delete_pin_reset_otp(phone_number: str) -> None:
    r = await get_redis()
    await r.delete(f"pin_reset:{phone_number}")


# ── Rate limiting: max calls per hour per number ──────────────────────────────
async def check_call_rate_limit(phone_number: str, max_calls: int = 10) -> bool:
    """Returns True if call is allowed, False if rate limit exceeded."""
    r = await get_redis()
    key = f"rate:{phone_number}"
    count = await r.incr(key)
    if count == 1:
        await r.expire(key, 3600)  # 1-hour window
    return count <= max_calls
