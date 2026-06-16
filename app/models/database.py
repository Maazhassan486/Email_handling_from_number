"""
app/models/database.py
SQLAlchemy async models + engine setup.
All tables from Section 3 of the architecture document.
"""
import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean, Column, DateTime, Integer, String, Text,
    ForeignKey, UniqueConstraint, Index, func
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, relationship

from app.core.config import get_settings

settings = get_settings()

# ── Async Engine ──────────────────────────────────────────────────────────────
engine = create_async_engine(
    settings.DATABASE_URL,
    pool_size=20,
    max_overflow=10,
    pool_pre_ping=True,
    echo=(settings.ENV == "development"),
)

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def get_db():
    """FastAPI dependency — yields an async DB session."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


# ── Base ──────────────────────────────────────────────────────────────────────
class Base(DeclarativeBase):
    pass


# ── users ─────────────────────────────────────────────────────────────────────
class User(Base):
    __tablename__ = "users"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    phone_number = Column(String(20), unique=True, nullable=False, index=True)
    pin_hash = Column(String(128), nullable=False)
    pin_failed_attempts = Column(Integer, default=0, nullable=False)
    pin_locked_until = Column(DateTime, nullable=True)
    email_address = Column(String(255), unique=True, nullable=False)
    display_name = Column(String(100), nullable=False)
    sms_recovery_number = Column(String(20), nullable=True)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=True)
    account_type = Column(String(20), default="personal", nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_call_at = Column(DateTime, nullable=True)

    # Relationships
    call_sessions = relationship("CallSession", back_populates="user")
    emails = relationship("Email", back_populates="user")


# ── tenants (Phase 2 — schema baked in from day one) ─────────────────────────
class Tenant(Base):
    __tablename__ = "tenants"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(100), nullable=False)
    subdomain = Column(String(50), unique=True, nullable=True)
    admin_user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


# ── external_accounts (Phase 3 — schema baked in) ────────────────────────────
class ExternalAccount(Base):
    __tablename__ = "external_accounts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    provider = Column(String(20), nullable=False)  # gmail, outlook, yahoo, imap
    email_address = Column(String(255), nullable=False)
    access_token_enc = Column(Text, nullable=True)
    refresh_token_enc = Column(Text, nullable=False)
    token_expiry = Column(DateTime, nullable=True)
    imap_host = Column(String(100), nullable=True)
    imap_port = Column(Integer, default=993)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


# ── call_sessions ─────────────────────────────────────────────────────────────
class CallSession(Base):
    __tablename__ = "call_sessions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    call_sid = Column(String(50), unique=True, nullable=False, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    caller_number = Column(String(20), nullable=False)
    started_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    ended_at = Column(DateTime, nullable=True)
    duration_seconds = Column(Integer, nullable=True)
    recording_url = Column(Text, nullable=True)
    twilio_recording_sid = Column(String(50), nullable=True)
    ended_reason = Column(String(50), nullable=True)

    user = relationship("User", back_populates="call_sessions")
    events = relationship("CallEvent", back_populates="call_session", foreign_keys="CallEvent.call_sid",
                          primaryjoin="CallSession.call_sid == CallEvent.call_sid")


# ── call_events (audit log) ───────────────────────────────────────────────────
class CallEvent(Base):
    __tablename__ = "call_events"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    call_sid = Column(String(50), nullable=False, index=True)
    event_type = Column(String(50), nullable=False)
    user_id = Column(UUID(as_uuid=True), nullable=True)
    payload = Column(JSONB, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    call_session = relationship(
        "CallSession",
        back_populates="events",
        foreign_keys=[call_sid],
        primaryjoin="CallEvent.call_sid == CallSession.call_sid",
    )


# ── emails (metadata cache — no raw body stored) ──────────────────────────────
class Email(Base):
    __tablename__ = "emails"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    zoho_message_id = Column(String(100), unique=True, nullable=False)
    from_address = Column(String(255), nullable=False)
    subject = Column(String(500), nullable=True)
    received_at = Column(DateTime, nullable=False)
    is_read = Column(Boolean, default=False)
    has_attachment = Column(Boolean, default=False)
    folder = Column(String(50), default="INBOX")

    user = relationship("User", back_populates="emails")


# ── Create all tables ─────────────────────────────────────────────────────────
async def create_all_tables():
    """Call once at startup to create tables if they don't exist."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
