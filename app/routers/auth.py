"""
app/routers/auth.py
Phase 1 — Authentication Flow (Section 5)

Every call from a registered number goes through:
  /auth/check     → caller ID lookup, lockout check
  /auth/pin       → collect PIN via keypad
  /auth/verify    → verify PIN, create session, redirect to menu
  /auth/recovery  → PIN reset via SMS OTP
"""
import logging
import secrets

from fastapi import APIRouter, Request, Depends
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession
from twilio.rest import Client as TwilioClient

from app.core.config import get_settings
from app.core.redis_client import (
    create_session, get_session, update_session,
    store_pin_reset_otp, get_pin_reset_otp, delete_pin_reset_otp,
    check_call_rate_limit,
)
from app.models.database import get_db, CallSession
from app.services import user_service
from app.services.twiml_builder import (
    twiml_gather_dtmf, twiml_hangup, twiml_redirect,
)
from app.core.logging_setup import persist_call_event
from app.core.twilio_security import validate_twilio_signature

settings = get_settings()
router = APIRouter(prefix="/auth", tags=["auth"])
logger = logging.getLogger(__name__)
XML = "text/xml"
BASE = settings.BASE_URL


def _twilio_client() -> TwilioClient:
    return TwilioClient(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)


# ── Entry point: /incoming-call → /auth/check ─────────────────────────────────
@router.post("/check")
async def auth_check(request: Request, db: AsyncSession = Depends(get_db)):
    """
    Called immediately after /incoming-call.
    Looks up caller, checks lockout, routes to registration or PIN entry.
    """
    form = await request.form()
    call_sid = form.get("CallSid")
    caller_number = form.get("From", "unknown")

    # Rate limit: max 10 calls/hour per number
    if not await check_call_rate_limit(caller_number):
        logger.warning(f"Rate limit exceeded: {caller_number}")
        return Response(content=twiml_hangup(
            "Too many calls from this number. Please try again later."
        ), media_type=XML)

    # Create a call session record in DB
    call_record = CallSession(call_sid=call_sid, caller_number=caller_number)
    db.add(call_record)
    await db.commit()

    # Look up user
    user = await user_service.get_user_by_phone(db, caller_number)

    if user is None:
        # New user → registration
        logger.info(f"New caller: {caller_number} → registration")
        return Response(content=twiml_redirect(f"{BASE}/register/start"), media_type=XML)

    # Check PIN lockout
    locked, unlock_time = user_service.is_locked_out(user)
    if locked:
        unlock_str = unlock_time.strftime("%I:%M %p UTC") if unlock_time else "soon"
        sms_hint = ""
        if user.sms_recovery_number:
            sms_hint = "Press 1 to receive a PIN reset code by text message. "
        twiml = twiml_gather_dtmf(
            prompt=(
                f"Your account is locked due to too many incorrect PIN attempts. "
                f"Please try again after {unlock_str}. {sms_hint}"
            ),
            action_url=f"{BASE}/auth/locked-action",
        )
        await persist_call_event(db, call_sid, "account_locked", user.id)
        return Response(content=twiml, media_type=XML)

    # Check if there's a pending PIN reset OTP
    otp = await get_pin_reset_otp(caller_number)
    has_otp = otp is not None

    # Seed basic session (not yet authed)
    await create_session(call_sid, {
        "call_sid": call_sid,
        "caller_number": caller_number,
        "user_id": str(user.id),
        "display_name": user.display_name,
        "email_address": user.email_address,
        "authed": False,
        "step": "pin_entry",
        "pin_attempts": 0,
        "has_otp": has_otp,
    })

    # Greet + ask for PIN
    hint = ""
    if has_otp:
        hint = "You have a reset code. Enter it now or enter your regular PIN. "

    twiml = twiml_gather_dtmf(
        prompt=f"Welcome back, {user.display_name}. {hint}Please enter your PIN on the keypad followed by the hash key.",
        action_url=f"{BASE}/auth/verify-pin",
        num_digits=6,
        finish_on_key="#",
        timeout=15,
    )
    return Response(content=twiml, media_type=XML)


# ── /auth/verify-pin ──────────────────────────────────────────────────────────
@router.post("/verify-pin")
async def auth_verify_pin(request: Request, db: AsyncSession = Depends(get_db)):
    form = await request.form()
    call_sid = form.get("CallSid")
    digits = form.get("Digits", "").strip()

    session = await get_session(call_sid)
    if not session:
        return Response(content=twiml_hangup("Session expired. Please call back."), media_type=XML)

    caller_number = session["caller_number"]
    user = await user_service.get_user_by_phone(db, caller_number)
    if not user:
        return Response(content=twiml_hangup("Account not found."), media_type=XML)

    pin_attempts = session.get("pin_attempts", 0)

    # Check OTP path first
    otp = await get_pin_reset_otp(caller_number)
    otp_match = otp and digits == otp

    # Check regular PIN
    pin_match = user_service.verify_pin(digits, user.pin_hash) if not otp_match else False

    if otp_match:
        # OTP accepted — clear it (single use) and prompt for new PIN
        await delete_pin_reset_otp(caller_number)
        await update_session(call_sid, {"step": "pin_reset", "otp_authed": True})
        twiml = twiml_gather_dtmf(
            prompt="Reset code accepted. Please enter your new PIN followed by hash.",
            action_url=f"{BASE}/auth/set-new-pin",
            num_digits=6,
            finish_on_key="#",
        )
        return Response(content=twiml, media_type=XML)

    elif pin_match:
        # ── PIN correct ──────────────────────────────────────────────────
        await user_service.clear_pin_failures(db, user)
        await update_session(call_sid, {
            "authed": True,
            "step": "menu",
            "pin_attempts": 0,
        })
        await persist_call_event(db, call_sid, "pin_success", user.id)
        logger.info(f"Auth success: {caller_number}")
        return Response(content=twiml_redirect(f"{BASE}/menu/main"), media_type=XML)

    else:
        # ── PIN wrong ────────────────────────────────────────────────────
        pin_attempts += 1
        await update_session(call_sid, {"pin_attempts": pin_attempts})
        await persist_call_event(db, call_sid, "pin_fail", user.id,
                                  {"attempts": pin_attempts})

        remaining_failures = await user_service.record_failed_pin(db, user)
        remaining_allowed = user_service.MAX_PIN_ATTEMPTS - remaining_failures

        if remaining_failures >= user_service.MAX_PIN_ATTEMPTS:
            # Lock the account
            if user.sms_recovery_number:
                otp_code = "".join(secrets.choice("0123456789") for _ in range(6))
                await store_pin_reset_otp(caller_number, otp_code)
                _twilio_client().messages.create(
                    body=f"Your Voice Email PIN reset code is: {otp_code}. Valid for 10 minutes.",
                    from_=settings.TWILIO_PHONE_NUMBER,
                    to=user.sms_recovery_number,
                )
                sms_msg = "A reset code has been sent to your recovery number."
            else:
                sms_msg = "You do not have an SMS recovery number on file."

            return Response(content=twiml_hangup(
                f"Too many incorrect PIN attempts. Your account is locked for "
                f"{user_service.LOCKOUT_MINUTES} minutes. {sms_msg} "
                "Please call back when you have your PIN."
            ), media_type=XML)

        twiml = twiml_gather_dtmf(
            prompt=f"Incorrect PIN. You have {remaining_allowed} attempt{'s' if remaining_allowed != 1 else ''} remaining. "
                   "Please try again followed by hash.",
            action_url=f"{BASE}/auth/verify-pin",
            num_digits=6,
            finish_on_key="#",
            timeout=15,
        )
        return Response(content=twiml, media_type=XML)


# ── /auth/locked-action ───────────────────────────────────────────────────────
@router.post("/locked-action")
async def auth_locked_action(request: Request, db: AsyncSession = Depends(get_db)):
    """Handles key press from locked-account message."""
    form = await request.form()
    call_sid = form.get("CallSid")
    caller_number = form.get("From", "unknown")
    digit = form.get("Digits", "").strip()

    if digit == "1":
        user = await user_service.get_user_by_phone(db, caller_number)
        if user and user.sms_recovery_number:
            otp_code = "".join(secrets.choice("0123456789") for _ in range(6))
            await store_pin_reset_otp(caller_number, otp_code)
            _twilio_client().messages.create(
                body=f"Your Voice Email PIN reset code is: {otp_code}. Valid for 10 minutes.",
                from_=settings.TWILIO_PHONE_NUMBER,
                to=user.sms_recovery_number,
            )
            return Response(content=twiml_hangup(
                "A reset code has been sent to your recovery number. "
                "Call back and enter the 6-digit code when prompted for your PIN."
            ), media_type=XML)

    return Response(content=twiml_hangup("Goodbye."), media_type=XML)


# ── /auth/set-new-pin ─────────────────────────────────────────────────────────
@router.post("/set-new-pin")
async def auth_set_new_pin(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    digits = form.get("Digits", "").strip()

    if len(digits) < 4:
        twiml = twiml_gather_dtmf(
            prompt="PIN must be 4 to 6 digits. Please try again followed by hash.",
            action_url=f"{BASE}/auth/set-new-pin",
            num_digits=6,
            finish_on_key="#",
        )
        return Response(content=twiml, media_type=XML)

    await update_session(call_sid, {"new_pin_pending": digits})
    twiml = twiml_gather_dtmf(
        prompt="Please enter your new PIN again to confirm. Press hash when done.",
        action_url=f"{BASE}/auth/confirm-new-pin",
        num_digits=6,
        finish_on_key="#",
    )
    return Response(content=twiml, media_type=XML)


@router.post("/confirm-new-pin")
async def auth_confirm_new_pin(request: Request, db: AsyncSession = Depends(get_db)):
    form = await request.form()
    call_sid = form.get("CallSid")
    digits = form.get("Digits", "").strip()

    session = await get_session(call_sid)
    if not session:
        return Response(content=twiml_hangup("Session expired."), media_type=XML)

    new_pin = session.get("new_pin_pending", "")
    if digits != new_pin:
        twiml = twiml_gather_dtmf(
            prompt="PINs did not match. Please enter your new PIN again followed by hash.",
            action_url=f"{BASE}/auth/set-new-pin",
            num_digits=6,
            finish_on_key="#",
        )
        return Response(content=twiml, media_type=XML)

    caller_number = session["caller_number"]
    user = await user_service.get_user_by_phone(db, caller_number)
    await user_service.update_user_pin(db, user, new_pin)

    await update_session(call_sid, {
        "authed": True,
        "step": "menu",
        "new_pin_pending": None,
    })

    await persist_call_event(db, call_sid, "pin_reset_complete", user.id)
    return Response(
        content=twiml_redirect(f"{BASE}/menu/main"),
        media_type=XML
    )
