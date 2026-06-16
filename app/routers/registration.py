"""
app/routers/registration.py
Phase 1 — Registration Flow (Section 4)

Step-by-step:
  /register/start         → greet + ask name
  /register/collect-name  → receive name speech, confirm
  /register/collect-pin   → ask for PIN via keypad
  /register/confirm-pin   → re-enter PIN for confirmation
  /register/recovery      → optional SMS recovery number
  /register/create        → create Zoho mailbox + DB user → go to menu
"""
import logging
import secrets

from fastapi import APIRouter, Request, Depends
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.redis_client import create_session, get_session, update_session
from app.models.database import get_db
from app.services import user_service
from app.services.groq_service import parse_display_name
from app.services.twiml_builder import (
    twiml_gather_dtmf,
    twiml_gather_speech,
    twiml_hangup,
    twiml_redirect,
    twiml_pause_say,
    spell_email,
)
from app.adapters.zoho_adapter import create_zoho_mailbox
from app.core.logging_setup import persist_call_event

settings = get_settings()
router = APIRouter(prefix="/register", tags=["registration"])
logger = logging.getLogger(__name__)

XML = "text/xml"
BASE = settings.BASE_URL


# ── /register/start ───────────────────────────────────────────────────────────
@router.post("/start")
async def register_start(request: Request):
    """First step: greet new caller and ask for their name."""
    form = await request.form()
    call_sid = form.get("CallSid")
    caller_number = form.get("From", "unknown")

    # Initialize registration session in Redis
    await create_session(call_sid, {
        "call_sid": call_sid,
        "caller_number": caller_number,
        "step": "registration_name",
        "authed": False,
        "reg_name_attempts": 0,
        "reg_pin_attempts": 0,
    })

    twiml = twiml_gather_speech(
        prompt=(
            "Welcome to Voice Email. It looks like you are calling for the first time. "
            "Let us set up your account. This will take about two minutes. "
            "Please say your first and last name after the tone."
        ),
        action_url=f"{BASE}/register/collect-name",
    )
    return Response(content=twiml, media_type=XML)


# ── /register/collect-name ────────────────────────────────────────────────────
@router.post("/collect-name")
async def register_collect_name(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    speech_result = form.get("SpeechResult", "").strip()

    session = await get_session(call_sid)
    if not session:
        return Response(content=twiml_hangup("Session expired. Please call back."), media_type=XML)

    attempts = session.get("reg_name_attempts", 0)

    if not speech_result:
        attempts += 1
        await update_session(call_sid, {"reg_name_attempts": attempts})
        if attempts >= 3:
            return Response(content=twiml_hangup(
                "We could not understand your name. Please call back and try again."
            ), media_type=XML)
        twiml = twiml_gather_speech(
            "Sorry, we did not catch that. Please say your first and last name.",
            action_url=f"{BASE}/register/collect-name",
        )
        return Response(content=twiml, media_type=XML)

    # Parse name with LLM
    display_name = await parse_display_name(speech_result)
    if not display_name:
        display_name = speech_result.title()  # fallback: capitalize what we got

    # Save name in session, ask for confirmation
    await update_session(call_sid, {
        "pending_name": display_name,
        "step": "registration_name_confirm",
    })

    twiml = twiml_gather_dtmf(
        prompt=f"I heard {display_name}. Press 1 to confirm or 2 to say your name again.",
        action_url=f"{BASE}/register/confirm-name",
    )
    return Response(content=twiml, media_type=XML)


# ── /register/confirm-name ────────────────────────────────────────────────────
@router.post("/confirm-name")
async def register_confirm_name(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    digit = form.get("Digits", "").strip()

    session = await get_session(call_sid)
    if not session:
        return Response(content=twiml_hangup("Session expired."), media_type=XML)

    if digit == "1":
        # Name confirmed — collect PIN
        twiml = twiml_gather_dtmf(
            prompt=(
                "Great! Now please choose a 4 to 6 digit PIN using your keypad. "
                "Press the hash key when you are done."
            ),
            action_url=f"{BASE}/register/collect-pin",
            num_digits=6,
            finish_on_key="#",
        )
        return Response(content=twiml, media_type=XML)
    else:
        # Re-ask name
        await update_session(call_sid, {"reg_name_attempts": 0})
        twiml = twiml_gather_speech(
            "No problem. Please say your first and last name.",
            action_url=f"{BASE}/register/collect-name",
        )
        return Response(content=twiml, media_type=XML)


# ── /register/collect-pin ─────────────────────────────────────────────────────
@router.post("/collect-pin")
async def register_collect_pin(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    digits = form.get("Digits", "").strip()

    session = await get_session(call_sid)
    if not session:
        return Response(content=twiml_hangup("Session expired."), media_type=XML)

    if len(digits) < 4:
        twiml = twiml_gather_dtmf(
            prompt="Your PIN must be 4 to 6 digits. Please try again and press hash when done.",
            action_url=f"{BASE}/register/collect-pin",
            num_digits=6,
            finish_on_key="#",
        )
        return Response(content=twiml, media_type=XML)

    # Save pending PIN (NEVER log this)
    await update_session(call_sid, {
        "pending_pin": digits,
        "step": "registration_pin_confirm",
    })

    twiml = twiml_gather_dtmf(
        prompt="Please enter your PIN again to confirm. Press hash when done.",
        action_url=f"{BASE}/register/confirm-pin",
        num_digits=6,
        finish_on_key="#",
    )
    return Response(content=twiml, media_type=XML)


# ── /register/confirm-pin ─────────────────────────────────────────────────────
@router.post("/confirm-pin")
async def register_confirm_pin(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    digits = form.get("Digits", "").strip()

    session = await get_session(call_sid)
    if not session:
        return Response(content=twiml_hangup("Session expired."), media_type=XML)

    pending_pin = session.get("pending_pin", "")
    attempts = session.get("reg_pin_attempts", 0)

    if digits != pending_pin:
        attempts += 1
        await update_session(call_sid, {"reg_pin_attempts": attempts})

        if attempts >= 3:
            twiml = twiml_gather_dtmf(
                prompt=(
                    "PINs did not match 3 times. Let us start over. "
                    "Please choose a new 4 to 6 digit PIN and press hash when done."
                ),
                action_url=f"{BASE}/register/collect-pin",
                num_digits=6,
                finish_on_key="#",
            )
        else:
            twiml = twiml_gather_dtmf(
                prompt="PINs did not match. Please enter your PIN again and press hash.",
                action_url=f"{BASE}/register/confirm-pin",
                num_digits=6,
                finish_on_key="#",
            )
        return Response(content=twiml, media_type=XML)

    # PINs match — ask for SMS recovery
    await update_session(call_sid, {"reg_pin_attempts": 0, "pin_confirmed": True})

    twiml = twiml_gather_dtmf(
        prompt=(
            "Great, your PIN is set! Would you like to add a phone number for PIN recovery by text message? "
            "Press 1 for yes or 2 to skip."
        ),
        action_url=f"{BASE}/register/recovery",
    )
    return Response(content=twiml, media_type=XML)


# ── /register/recovery ────────────────────────────────────────────────────────
@router.post("/recovery")
async def register_recovery(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    digit = form.get("Digits", "").strip()

    session = await get_session(call_sid)
    if not session:
        return Response(content=twiml_hangup("Session expired."), media_type=XML)

    if digit == "1":
        # Ask for recovery number
        twiml = twiml_gather_dtmf(
            prompt="Please enter your recovery phone number including country code. Press hash when done.",
            action_url=f"{BASE}/register/save-recovery",
            num_digits=15,
            finish_on_key="#",
        )
        return Response(content=twiml, media_type=XML)
    else:
        # Skip recovery — go straight to create
        await update_session(call_sid, {"sms_recovery": None})
        return Response(content=twiml_redirect(f"{BASE}/register/create"), media_type=XML)


# ── /register/save-recovery ───────────────────────────────────────────────────
@router.post("/save-recovery")
async def register_save_recovery(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    digits = form.get("Digits", "").strip()

    await update_session(call_sid, {"sms_recovery": f"+{digits}"})
    return Response(content=twiml_redirect(f"{BASE}/register/create"), media_type=XML)


# ── /register/create ─────────────────────────────────────────────────────────
@router.post("/create")
async def register_create(request: Request, db: AsyncSession = Depends(get_db)):
    """Final step: create Zoho mailbox, save user to DB, announce email address."""
    form = await request.form()
    call_sid = form.get("CallSid")

    session = await get_session(call_sid)
    if not session:
        return Response(content=twiml_hangup("Session expired. Please call back."), media_type=XML)

    display_name = session.get("pending_name", "User")
    pin = session.get("pending_pin", "")
    caller_number = session.get("caller_number", "")
    sms_recovery = session.get("sms_recovery")

    # Generate email local part
    account_name_base = display_name.lower().replace(" ", ".").replace("..", ".")
    account_name_base = "".join(c for c in account_name_base if c.isalnum() or c == ".")

    # Check for collisions in DB
    from sqlalchemy import select
    from app.models.database import User as UserModel

    existing = await db.execute(
        select(UserModel.email_address).where(
            UserModel.email_address.like(f"{account_name_base}%@{settings.ZOHO_DOMAIN}")
        )
    )
    existing_emails = [row[0] for row in existing.fetchall()]
    email_address = user_service.generate_email_address(display_name, existing_emails)
    account_name = email_address.split("@")[0]

    # Create Zoho mailbox (with retries)
    zoho_ok = False
    for attempt in range(3):
        try:
            await create_zoho_mailbox(display_name, account_name)
            zoho_ok = True
            break
        except ValueError as e:
            # Name collision — try incrementing
            account_name = f"{account_name_base}{attempt + 2}"
            email_address = f"{account_name}@{settings.ZOHO_DOMAIN}"
        except Exception as e:
            logger.error(f"Zoho mailbox creation attempt {attempt+1} failed: {e}")
            import sentry_sdk
            sentry_sdk.capture_exception(e)
            import asyncio
            await asyncio.sleep(2 ** attempt)

    if not zoho_ok:
        twiml = twiml_hangup(
            "We encountered an issue setting up your mailbox. "
            "Please call back in an hour and we will try again. Sorry for the inconvenience."
        )
        return Response(content=twiml, media_type=XML)

    # Save user to DB
    try:
        new_user = await user_service.create_user(
            db=db,
            phone_number=caller_number,
            display_name=display_name,
            pin=pin,
            email_address=email_address,
            sms_recovery_number=sms_recovery,
        )
    except Exception as e:
        logger.error(f"DB user creation failed: {e}")
        import sentry_sdk
        sentry_sdk.capture_exception(e)
        # TODO: roll back Zoho mailbox creation
        return Response(content=twiml_hangup(
            "We had a technical issue. Please call back in a moment."
        ), media_type=XML)

    # Log event
    await persist_call_event(db, call_sid, "registration_complete", new_user.id, {
        "email": email_address,
    })

    # Update session to authenticated
    await update_session(call_sid, {
        "user_id": str(new_user.id),
        "display_name": display_name,
        "email_address": email_address,
        "authed": True,
        "step": "menu",
        "pending_pin": None,  # Clear PIN from session
        "pending_name": None,
    })

    # Announce email address
    spelled = spell_email(email_address)
    from app.services.twiml_builder import twiml_gather_dtmf
    twiml = twiml_gather_dtmf(
        prompt=(
            f"Your account is set up, {display_name}! "
            f"Your email address is: {email_address}. "
            f"Let me spell that: {spelled}. "
            "Press 1 to hear your email address again or any other key to go to your inbox."
        ),
        action_url=f"{BASE}/register/announce-email",
    )
    return Response(content=twiml, media_type=XML)


# ── /register/announce-email ──────────────────────────────────────────────────
@router.post("/announce-email")
async def register_announce_email(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    digit = form.get("Digits", "").strip()

    session = await get_session(call_sid)
    if not session:
        return Response(content=twiml_hangup("Session expired."), media_type=XML)

    if digit == "1":
        email_address = session.get("email_address", "")
        spelled = spell_email(email_address)
        twiml = twiml_gather_dtmf(
            prompt=f"Your email address is: {email_address}. Spelled: {spelled}. "
                   "Press any key to continue to your inbox.",
            action_url=f"{BASE}/register/announce-email",
        )
        return Response(content=twiml, media_type=XML)
    else:
        return Response(content=twiml_redirect(f"{BASE}/menu/main"), media_type=XML)
