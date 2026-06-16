"""
app/services/user_service.py
Handles all user operations: lookup, registration, PIN verify, lockout.
"""
import secrets
import string
import uuid
import logging
from datetime import datetime, timedelta
from typing import Optional

import bcrypt
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import User
from app.core.config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)

MAX_PIN_ATTEMPTS = 5
LOCKOUT_MINUTES = 15


# ── Lookup ────────────────────────────────────────────────────────────────────
async def get_user_by_phone(db: AsyncSession, phone_number: str) -> Optional[User]:
    result = await db.execute(
        select(User).where(User.phone_number == phone_number, User.is_active == True)
    )
    return result.scalar_one_or_none()


async def get_user_by_id(db: AsyncSession, user_id: uuid.UUID) -> Optional[User]:
    result = await db.execute(
        select(User).where(User.id == user_id)
    )
    return result.scalar_one_or_none()


# ── PIN utilities ─────────────────────────────────────────────────────────────
def hash_pin(pin: str) -> str:
    """bcrypt hash a PIN. NEVER store raw PIN."""
    return bcrypt.hashpw(pin.encode(), bcrypt.gensalt(rounds=12)).decode()


def verify_pin(entered_pin: str, stored_hash: str) -> bool:
    """Constant-time bcrypt comparison."""
    return bcrypt.checkpw(entered_pin.encode(), stored_hash.encode())


# ── Lockout ───────────────────────────────────────────────────────────────────
def is_locked_out(user: User) -> tuple[bool, Optional[datetime]]:
    """Returns (is_locked, unlock_time)."""
    if user.pin_locked_until and user.pin_locked_until > datetime.utcnow():
        return True, user.pin_locked_until
    return False, None


async def record_failed_pin(db: AsyncSession, user: User) -> int:
    """Increment failed attempts; lock account if threshold reached."""
    new_count = (user.pin_failed_attempts or 0) + 1
    locked_until = None

    if new_count >= MAX_PIN_ATTEMPTS:
        locked_until = datetime.utcnow() + timedelta(minutes=LOCKOUT_MINUTES)
        logger.warning(f"Account locked: {user.phone_number} after {new_count} failed PINs")

    await db.execute(
        update(User)
        .where(User.id == user.id)
        .values(pin_failed_attempts=new_count, pin_locked_until=locked_until)
    )
    await db.commit()
    return new_count


async def clear_pin_failures(db: AsyncSession, user: User) -> None:
    """Reset failure counter after successful auth."""
    await db.execute(
        update(User)
        .where(User.id == user.id)
        .values(pin_failed_attempts=0, pin_locked_until=None, last_call_at=datetime.utcnow())
    )
    await db.commit()


async def update_user_pin(db: AsyncSession, user: User, new_pin: str) -> None:
    """Update a user's PIN hash."""
    await db.execute(
        update(User)
        .where(User.id == user.id)
        .values(pin_hash=hash_pin(new_pin), pin_failed_attempts=0, pin_locked_until=None)
    )
    await db.commit()


# ── Registration ──────────────────────────────────────────────────────────────
def generate_email_address(display_name: str, existing_emails: list[str]) -> str:
    """
    Convert display name to email local part.
    Append a number on collision (john.doe → john.doe2 → john.doe3).
    """
    clean = display_name.lower().strip().replace(" ", ".")
    # Keep only letters, digits, dots
    clean = "".join(c for c in clean if c.isalnum() or c == ".")
    clean = clean.strip(".")

    candidate = f"{clean}@{settings.ZOHO_DOMAIN}"
    if candidate not in existing_emails:
        return candidate

    for i in range(2, 100):
        candidate = f"{clean}{i}@{settings.ZOHO_DOMAIN}"
        if candidate not in existing_emails:
            return candidate

    # Fallback: random suffix
    suffix = "".join(secrets.choice(string.digits) for _ in range(4))
    return f"{clean}{suffix}@{settings.ZOHO_DOMAIN}"


async def create_user(
    db: AsyncSession,
    phone_number: str,
    display_name: str,
    pin: str,
    email_address: str,
    sms_recovery_number: Optional[str] = None,
) -> User:
    """Create and persist a new user. PIN is hashed before storage."""
    user = User(
        phone_number=phone_number,
        display_name=display_name,
        pin_hash=hash_pin(pin),
        email_address=email_address,
        sms_recovery_number=sms_recovery_number,
        account_type="personal",
        is_active=True,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    logger.info(f"New user registered: {phone_number} → {email_address}")
    return user
