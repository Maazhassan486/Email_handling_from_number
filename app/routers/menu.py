"""
app/routers/menu.py
Phase 1 — Main Call Menu + Email Actions (Section 6)

/menu/main          → main menu (keys 1-4, 0, *)
/menu/inbox         → read inbox headers
/menu/read          → read full email body
/menu/reply         → voice-record reply
/menu/reply-save    → transcribe + confirm + send reply
/menu/compose       → compose new email (to → subject → body)
/menu/compose-*     → each step
/menu/delete        → confirm + delete email
/menu/sent          → read sent folder
/menu/settings      → account settings stub
"""
import json
import logging
import uuid
from typing import Optional

import httpx
from fastapi import APIRouter, Request, Depends
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.redis_client import get_session, update_session
from app.core.logging_setup import persist_call_event
from app.models.database import get_db
from app.adapters.zoho_adapter import ZohoAdapter, EmailMeta, EmailMessage
from app.services import user_service
from app.services.groq_service import (
    transcribe_audio, parse_email_address, extract_verification_code, draft_email_body
)
from app.services.twiml_builder import (
    twiml_gather_dtmf, twiml_gather_speech, twiml_record_speech,
    twiml_hangup, twiml_redirect, twiml_pause_say, relative_time,
    speak_digits_slowly,
)

settings = get_settings()
router = APIRouter(prefix="/menu", tags=["menu"])
logger = logging.getLogger(__name__)
XML = "text/xml"
BASE = settings.BASE_URL


# ── Auth guard ────────────────────────────────────────────────────────────────
async def _require_auth(call_sid: str) -> Optional[dict]:
    """Return session dict if authenticated, else None."""
    session = await get_session(call_sid)
    if not session or not session.get("authed"):
        return None
    return session


async def _get_adapter(session: dict) -> ZohoAdapter:
    """Build email adapter for the current session user."""
    # In Phase 1, app password is stored alongside user record.
    # For the demo, we load it from a user attribute.
    # In production, store encrypted in DB and decrypt here.
    app_password = session.get("zoho_app_password", "")
    return ZohoAdapter(session["email_address"], app_password)


# ── /menu/main ────────────────────────────────────────────────────────────────
@router.post("/main")
async def main_menu(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    name = session.get("display_name", "")
    await update_session(call_sid, {"step": "menu"})

    twiml = twiml_gather_dtmf(
        prompt=(
            f"Welcome back, {name}. Main menu. "
            "Press 1 for your inbox. "
            "Press 2 to compose a new email. "
            "Press 3 for sent messages. "
            "Press 4 for account settings. "
            "Press 0 to repeat this menu. "
            "Press star to hang up."
        ),
        action_url=f"{BASE}/menu/dispatch",
        timeout=15,
    )
    return Response(content=twiml, media_type=XML)


@router.post("/dispatch")
async def menu_dispatch(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    digit = form.get("Digits", "").strip()

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    routes = {
        "1": f"{BASE}/menu/inbox",
        "2": f"{BASE}/menu/compose-to",
        "3": f"{BASE}/menu/sent",
        "4": f"{BASE}/menu/settings",
        "0": f"{BASE}/menu/main",
        "*": None,  # hang up
    }

    target = routes.get(digit)
    if target is None:
        return Response(content=twiml_hangup("Thank you for calling Voice Email. Goodbye!"), media_type=XML)
    return Response(content=twiml_redirect(target), media_type=XML)


# ── /menu/inbox ───────────────────────────────────────────────────────────────
@router.post("/inbox")
async def inbox(request: Request, db: AsyncSession = Depends(get_db)):
    """Fetch inbox and read first email header."""
    form = await request.form()
    call_sid = form.get("CallSid")

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    adapter = await _get_adapter(session)
    emails = await adapter.get_inbox(limit=20)

    if not emails:
        twiml = twiml_gather_dtmf(
            prompt="Your inbox is empty. Press 1 to return to the main menu.",
            action_url=f"{BASE}/menu/main",
        )
        return Response(content=twiml, media_type=XML)

    # Store email list in session
    email_data = [
        {
            "uid": e.uid,
            "from": e.from_address,
            "subject": e.subject,
            "received_at": e.received_at.isoformat(),
            "is_read": e.is_read,
            "has_attachment": e.has_attachment,
        }
        for e in emails
    ]

    unread_count = sum(1 for e in emails if not e.is_read)
    total_count = len(emails)

    await update_session(call_sid, {
        "email_list": email_data,
        "email_cursor": 0,
        "step": "inbox",
    })

    await persist_call_event(db, call_sid, "inbox_opened", session.get("user_id"),
                              {"unread": unread_count, "total": total_count})

    return Response(
        content=twiml_redirect(f"{BASE}/menu/read-header"),
        media_type=XML
    )


# ── /menu/read-header ─────────────────────────────────────────────────────────
@router.post("/read-header")
async def read_header(request: Request):
    """Announce current email header."""
    form = await request.form()
    call_sid = form.get("CallSid")

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    email_list = session.get("email_list", [])
    cursor = session.get("email_cursor", 0)

    if not email_list or cursor >= len(email_list):
        twiml = twiml_gather_dtmf(
            prompt="You have reached the end of your inbox. Press 1 to return to the main menu or 2 to go back to the first email.",
            action_url=f"{BASE}/menu/inbox-end",
        )
        return Response(content=twiml, media_type=XML)

    email = email_list[cursor]
    total = len(email_list)
    from datetime import datetime
    received_at = datetime.fromisoformat(email["received_at"])
    time_str = relative_time(received_at)
    unread_label = " (unread)" if not email["is_read"] else ""
    att_label = " with attachment" if email["has_attachment"] else ""

    twiml = twiml_gather_dtmf(
        prompt=(
            f"Email {cursor + 1} of {total}{unread_label}. "
            f"From {email['from']}. "
            f"Subject: {email['subject']}{att_label}. "
            f"Received {time_str}. "
            "Press 1 to read, 2 for next email, 3 to delete, 4 to reply, "
            "or 0 to return to main menu."
        ),
        action_url=f"{BASE}/menu/email-action",
        timeout=15,
    )
    return Response(content=twiml, media_type=XML)


@router.post("/email-action")
async def email_action(request: Request, db: AsyncSession = Depends(get_db)):
    form = await request.form()
    call_sid = form.get("CallSid")
    digit = form.get("Digits", "").strip()

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    routes = {
        "1": f"{BASE}/menu/read-body",
        "2": f"{BASE}/menu/next-email",
        "3": f"{BASE}/menu/delete-confirm",
        "4": f"{BASE}/menu/reply",
        "0": f"{BASE}/menu/main",
    }
    target = routes.get(digit, f"{BASE}/menu/read-header")
    return Response(content=twiml_redirect(target), media_type=XML)


# ── /menu/next-email ─────────────────────────────────────────────────────────
@router.post("/next-email")
async def next_email(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    cursor = session.get("email_cursor", 0) + 1
    email_list = session.get("email_list", [])

    if cursor >= len(email_list):
        twiml = twiml_gather_dtmf(
            prompt="No more emails. Press 1 to go back to the first email or 0 for main menu.",
            action_url=f"{BASE}/menu/inbox-end",
        )
        return Response(content=twiml, media_type=XML)

    await update_session(call_sid, {"email_cursor": cursor})
    return Response(content=twiml_redirect(f"{BASE}/menu/read-header"), media_type=XML)


@router.post("/inbox-end")
async def inbox_end(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    digit = form.get("Digits", "").strip()

    if digit == "1":
        await update_session(call_sid, {"email_cursor": 0})
        return Response(content=twiml_redirect(f"{BASE}/menu/read-header"), media_type=XML)
    return Response(content=twiml_redirect(f"{BASE}/menu/main"), media_type=XML)


# ── /menu/read-body ───────────────────────────────────────────────────────────
@router.post("/read-body")
async def read_body(request: Request, db: AsyncSession = Depends(get_db)):
    """Fetch full email body and read it aloud."""
    form = await request.form()
    call_sid = form.get("CallSid")

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    email_list = session.get("email_list", [])
    cursor = session.get("email_cursor", 0)

    if cursor >= len(email_list):
        return Response(content=twiml_redirect(f"{BASE}/menu/main"), media_type=XML)

    email_meta = email_list[cursor]
    adapter = await _get_adapter(session)
    email_msg = await adapter.get_message(email_meta["uid"])

    if not email_msg:
        twiml = twiml_gather_dtmf(
            prompt="Could not load that email. Press 1 to try again or 0 for main menu.",
            action_url=f"{BASE}/menu/email-action",
        )
        return Response(content=twiml, media_type=XML)

    # Check for verification code BEFORE reading body
    otp = extract_verification_code(email_msg.body)
    otp_announcement = ""
    if otp:
        slow_otp = speak_digits_slowly(otp)
        otp_announcement = (
            f"This email contains a verification code: {slow_otp}. "
            f"The code is: {slow_otp}. "
        )
        await persist_call_event(db, call_sid, "verification_code_read",
                                  session.get("user_id"),
                                  {"email_uid": email_meta["uid"],
                                   "partial_code": otp[:2] + "****"})

    # Truncate very long emails for TTS
    body = email_msg.body[:2000] if email_msg.body else "(no body)"
    if len(email_msg.body) > 2000:
        body += " ... Email truncated. "

    att_prompt = ""
    if email_msg.has_attachment:
        att_prompt = "This email has an attachment. Press 3 to have it read aloud. "

    await persist_call_event(db, call_sid, "email_read", session.get("user_id"),
                              {"email_uid": email_meta["uid"],
                               "subject": email_meta["subject"][:50]})

    twiml = twiml_gather_dtmf(
        prompt=(
            f"From {email_msg.from_address}. Subject: {email_msg.subject}. "
            f"{otp_announcement}"
            f"Message: {body} "
            f"{att_prompt}"
            "Press 1 to reply, 2 to delete, 4 for next email, or 0 for main menu."
        ),
        action_url=f"{BASE}/menu/post-read-action",
        timeout=20,
    )
    return Response(content=twiml, media_type=XML)


@router.post("/post-read-action")
async def post_read_action(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    digit = form.get("Digits", "").strip()

    routes = {
        "1": f"{BASE}/menu/reply",
        "2": f"{BASE}/menu/delete-confirm",
        "3": f"{BASE}/menu/read-attachment",
        "4": f"{BASE}/menu/next-email",
        "0": f"{BASE}/menu/main",
    }
    target = routes.get(digit, f"{BASE}/menu/main")
    return Response(content=twiml_redirect(target), media_type=XML)


# ── /menu/delete-confirm ──────────────────────────────────────────────────────
@router.post("/delete-confirm")
async def delete_confirm(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    email_list = session.get("email_list", [])
    cursor = session.get("email_cursor", 0)
    subject = email_list[cursor]["subject"] if email_list else "this email"

    twiml = twiml_gather_dtmf(
        prompt=f"Press 1 to confirm deleting '{subject}' or any other key to cancel.",
        action_url=f"{BASE}/menu/delete-execute",
    )
    return Response(content=twiml, media_type=XML)


@router.post("/delete-execute")
async def delete_execute(request: Request, db: AsyncSession = Depends(get_db)):
    form = await request.form()
    call_sid = form.get("CallSid")
    digit = form.get("Digits", "").strip()

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    if digit != "1":
        return Response(content=twiml_redirect(f"{BASE}/menu/read-header"), media_type=XML)

    email_list = session.get("email_list", [])
    cursor = session.get("email_cursor", 0)

    if email_list and cursor < len(email_list):
        uid = email_list[cursor]["uid"]
        adapter = await _get_adapter(session)
        await adapter.delete(uid)

        # Remove from in-session list
        email_list.pop(cursor)
        new_cursor = min(cursor, len(email_list) - 1) if email_list else 0
        await update_session(call_sid, {
            "email_list": email_list,
            "email_cursor": new_cursor,
        })

        await persist_call_event(db, call_sid, "email_delete",
                                  session.get("user_id"), {"uid": uid})

    twiml = twiml_gather_dtmf(
        prompt="Email deleted. Press 1 to continue reading your inbox or 0 for main menu.",
        action_url=f"{BASE}/menu/post-delete",
    )
    return Response(content=twiml, media_type=XML)


@router.post("/post-delete")
async def post_delete(request: Request):
    form = await request.form()
    digit = form.get("Digits", "").strip()
    return Response(
        content=twiml_redirect(f"{BASE}/menu/read-header" if digit == "1" else f"{BASE}/menu/main"),
        media_type=XML,
    )


# ── /menu/reply ───────────────────────────────────────────────────────────────
@router.post("/reply")
async def reply_prompt(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    twiml = twiml_record_speech(
        prompt=(
            "Recording your reply. Speak after the tone. "
            "Press the hash key when you are done."
        ),
        action_url=f"{BASE}/menu/reply-process",
        max_length=180,
        finish_on_key="#",
    )
    return Response(content=twiml, media_type=XML)


@router.post("/reply-process")
async def reply_process(request: Request):
    """Download Twilio recording, transcribe with Groq, confirm with user."""
    form = await request.form()
    call_sid = form.get("CallSid")
    recording_url = form.get("RecordingUrl", "")

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    # Download audio from Twilio (add .mp3 for compressed format)
    transcript = ""
    if recording_url:
        try:
            async with httpx.AsyncClient(
                auth=(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
            ) as client:
                resp = await client.get(f"{recording_url}.mp3", timeout=30)
                if resp.status_code == 200:
                    transcript = await transcribe_audio(resp.content, "mp3")
        except Exception as e:
            logger.error(f"Failed to download/transcribe recording: {e}")

    if not transcript:
        twiml = twiml_gather_dtmf(
            prompt="Sorry, we could not understand your message. Press 1 to try again or 0 to cancel.",
            action_url=f"{BASE}/menu/reply-retry",
        )
        return Response(content=twiml, media_type=XML)

    # Clean up with LLM
    cleaned = await draft_email_body(transcript)
    await update_session(call_sid, {"pending_reply_body": cleaned})

    twiml = twiml_gather_dtmf(
        prompt=(
            f"You said: {cleaned}. "
            "Press 1 to send, 2 to re-record, or 3 to cancel."
        ),
        action_url=f"{BASE}/menu/reply-send",
        timeout=15,
    )
    return Response(content=twiml, media_type=XML)


@router.post("/reply-retry")
async def reply_retry(request: Request):
    form = await request.form()
    digit = form.get("Digits", "").strip()
    return Response(
        content=twiml_redirect(f"{BASE}/menu/reply" if digit == "1" else f"{BASE}/menu/read-header"),
        media_type=XML,
    )


@router.post("/reply-send")
async def reply_send(request: Request, db: AsyncSession = Depends(get_db)):
    form = await request.form()
    call_sid = form.get("CallSid")
    digit = form.get("Digits", "").strip()

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    if digit == "2":
        return Response(content=twiml_redirect(f"{BASE}/menu/reply"), media_type=XML)
    if digit == "3":
        return Response(content=twiml_redirect(f"{BASE}/menu/main"), media_type=XML)

    # Send reply
    email_list = session.get("email_list", [])
    cursor = session.get("email_cursor", 0)
    body = session.get("pending_reply_body", "")

    if email_list and cursor < len(email_list):
        email_meta = email_list[cursor]
        adapter = await _get_adapter(session)
        try:
            await adapter.send(
                to=email_meta["from"],
                subject=f"Re: {email_meta['subject']}",
                body=body,
            )
            await persist_call_event(db, call_sid, "email_reply",
                                      session.get("user_id"),
                                      {"to": email_meta["from"],
                                       "subject": email_meta["subject"][:50]})
            prompt = "Reply sent successfully. "
        except Exception as e:
            logger.error(f"Reply send error: {e}")
            prompt = "There was an error sending your reply. "
    else:
        prompt = "Could not send reply — no email selected. "

    twiml = twiml_gather_dtmf(
        prompt=prompt + "Press 1 for your inbox or 0 for main menu.",
        action_url=f"{BASE}/menu/post-action",
    )
    return Response(content=twiml, media_type=XML)


# ── /menu/compose-* ───────────────────────────────────────────────────────────
@router.post("/compose-to")
async def compose_to(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    await update_session(call_sid, {"compose_step": "to", "compose_to_attempts": 0})
    twiml = twiml_gather_speech(
        prompt="Who would you like to send to? Please say the email address.",
        action_url=f"{BASE}/menu/compose-to-capture",
    )
    return Response(content=twiml, media_type=XML)


@router.post("/compose-to-capture")
async def compose_to_capture(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    speech = form.get("SpeechResult", "").strip()

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    attempts = session.get("compose_to_attempts", 0)

    if not speech:
        attempts += 1
        await update_session(call_sid, {"compose_to_attempts": attempts})
        if attempts >= 3:
            return Response(content=twiml_redirect(f"{BASE}/menu/main"), media_type=XML)
        return Response(content=twiml_gather_speech(
            "Sorry, please say the email address again.",
            action_url=f"{BASE}/menu/compose-to-capture",
        ), media_type=XML)

    email_addr = await parse_email_address(speech)
    if not email_addr:
        attempts += 1
        await update_session(call_sid, {"compose_to_attempts": attempts})
        twiml = twiml_gather_speech(
            f"I could not parse that as an email address. You said: {speech}. Please try again.",
            action_url=f"{BASE}/menu/compose-to-capture",
        )
        return Response(content=twiml, media_type=XML)

    await update_session(call_sid, {"compose_to": email_addr})
    twiml = twiml_gather_dtmf(
        prompt=f"Sending to {email_addr}. Press 1 to confirm or 2 to re-say the address.",
        action_url=f"{BASE}/menu/compose-to-confirm",
    )
    return Response(content=twiml, media_type=XML)


@router.post("/compose-to-confirm")
async def compose_to_confirm(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    digit = form.get("Digits", "").strip()

    if digit != "1":
        return Response(content=twiml_redirect(f"{BASE}/menu/compose-to"), media_type=XML)

    twiml = twiml_gather_speech(
        prompt="Please say the subject of your email.",
        action_url=f"{BASE}/menu/compose-subject",
    )
    return Response(content=twiml, media_type=XML)


@router.post("/compose-subject")
async def compose_subject(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    speech = form.get("SpeechResult", "").strip()

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    if not speech:
        return Response(content=twiml_gather_speech(
            "Please say the subject of your email.",
            action_url=f"{BASE}/menu/compose-subject",
        ), media_type=XML)

    await update_session(call_sid, {"compose_subject": speech})
    twiml = twiml_gather_dtmf(
        prompt=f"Subject: {speech}. Press 1 to confirm or 2 to re-say.",
        action_url=f"{BASE}/menu/compose-subject-confirm",
    )
    return Response(content=twiml, media_type=XML)


@router.post("/compose-subject-confirm")
async def compose_subject_confirm(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    digit = form.get("Digits", "").strip()

    if digit != "1":
        return Response(content=twiml_redirect(f"{BASE}/menu/compose-to"), media_type=XML)

    twiml = twiml_record_speech(
        prompt="Now say your message. Press the hash key when you are done.",
        action_url=f"{BASE}/menu/compose-body",
        max_length=180,
    )
    return Response(content=twiml, media_type=XML)


@router.post("/compose-body")
async def compose_body(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")
    recording_url = form.get("RecordingUrl", "")

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    transcript = ""
    if recording_url:
        try:
            async with httpx.AsyncClient(
                auth=(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
            ) as client:
                resp = await client.get(f"{recording_url}.mp3", timeout=30)
                if resp.status_code == 200:
                    transcript = await transcribe_audio(resp.content, "mp3")
        except Exception as e:
            logger.error(f"Compose body transcribe error: {e}")

    if not transcript:
        return Response(content=twiml_redirect(f"{BASE}/menu/compose-subject-confirm"), media_type=XML)

    cleaned = await draft_email_body(transcript)
    await update_session(call_sid, {"compose_body": cleaned})

    to = session.get("compose_to", "")
    subject = session.get("compose_subject", "")

    twiml = twiml_gather_dtmf(
        prompt=(
            f"Ready to send. To: {to}. Subject: {subject}. "
            f"Message: {cleaned[:300]}{'...' if len(cleaned) > 300 else ''}. "
            "Press 1 to send, 2 to edit, or 3 to cancel."
        ),
        action_url=f"{BASE}/menu/compose-send",
        timeout=20,
    )
    return Response(content=twiml, media_type=XML)


@router.post("/compose-send")
async def compose_send(request: Request, db: AsyncSession = Depends(get_db)):
    form = await request.form()
    call_sid = form.get("CallSid")
    digit = form.get("Digits", "").strip()

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    if digit == "2":
        return Response(content=twiml_redirect(f"{BASE}/menu/compose-to"), media_type=XML)
    if digit == "3":
        return Response(content=twiml_redirect(f"{BASE}/menu/main"), media_type=XML)

    to = session.get("compose_to", "")
    subject = session.get("compose_subject", "")
    body = session.get("compose_body", "")

    adapter = await _get_adapter(session)
    prompt = "Email sent! "
    try:
        await adapter.send(to=to, subject=subject, body=body)
        await persist_call_event(db, call_sid, "email_compose_sent",
                                  session.get("user_id"),
                                  {"to": to, "subject": subject[:50]})
    except Exception as e:
        logger.error(f"Compose send error: {e}")
        prompt = "There was an error sending your email. "

    twiml = twiml_gather_dtmf(
        prompt=prompt + "Press 1 for your inbox or 0 for main menu.",
        action_url=f"{BASE}/menu/post-action",
    )
    return Response(content=twiml, media_type=XML)


# ── /menu/post-action (shared) ────────────────────────────────────────────────
@router.post("/post-action")
async def post_action(request: Request):
    form = await request.form()
    digit = form.get("Digits", "").strip()
    return Response(
        content=twiml_redirect(f"{BASE}/menu/inbox" if digit == "1" else f"{BASE}/menu/main"),
        media_type=XML,
    )


# ── /menu/sent ────────────────────────────────────────────────────────────────
@router.post("/sent")
async def sent_folder(request: Request):
    # TODO: Implement sent folder reading (same pattern as inbox but SENT folder)
    twiml = twiml_gather_dtmf(
        prompt="Sent folder coming soon. Press 1 to return to the main menu.",
        action_url=f"{BASE}/menu/main",
    )
    return Response(content=twiml, media_type=XML)


# ── /menu/settings ────────────────────────────────────────────────────────────
@router.post("/settings")
async def account_settings(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid")

    twiml = twiml_gather_dtmf(
        prompt=(
            "Account settings. "
            "Press 1 to change your PIN. "
            "Press 2 to update your recovery number. "
            "Press 0 to return to the main menu."
        ),
        action_url=f"{BASE}/menu/settings-dispatch",
    )
    return Response(content=twiml, media_type=XML)


@router.post("/settings-dispatch")
async def settings_dispatch(request: Request):
    form = await request.form()
    digit = form.get("Digits", "").strip()
    routes = {
        "1": f"{BASE}/auth/set-new-pin",
        "2": f"{BASE}/menu/main",  # TODO: recovery update flow
        "0": f"{BASE}/menu/main",
    }
    return Response(content=twiml_redirect(routes.get(digit, f"{BASE}/menu/main")), media_type=XML)


# ── /menu/read-attachment ────────────────────────────────────────────────────
@router.post("/read-attachment")
async def read_attachment(request: Request, db: AsyncSession = Depends(get_db)):
    """Download attachment and send to AWS Textract for OCR, then TTS."""
    form = await request.form()
    call_sid = form.get("CallSid")

    session = await _require_auth(call_sid)
    if not session:
        return Response(content=twiml_redirect(f"{BASE}/auth/check"), media_type=XML)

    email_list = session.get("email_list", [])
    cursor = session.get("email_cursor", 0)

    if not email_list or cursor >= len(email_list):
        return Response(content=twiml_redirect(f"{BASE}/menu/main"), media_type=XML)

    email_meta = email_list[cursor]
    adapter = await _get_adapter(session)
    email_msg = await adapter.get_message(email_meta["uid"])

    if not email_msg or not email_msg.attachments:
        twiml = twiml_gather_dtmf(
            prompt="No readable attachment found. Press 1 to return to the email.",
            action_url=f"{BASE}/menu/read-header",
        )
        return Response(content=twiml, media_type=XML)

    # Process first attachment
    filename, file_bytes = email_msg.attachments[0]

    try:
        import boto3
        textract = boto3.client(
            "textract",
            region_name=settings.AWS_REGION,
            aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
            aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
        )
        response = textract.detect_document_text(
            Document={"Bytes": file_bytes}
        )
        lines = [
            block["Text"]
            for block in response.get("Blocks", [])
            if block["BlockType"] == "LINE"
        ]
        extracted_text = " ".join(lines)[:2000]  # TTS limit
        await persist_call_event(db, call_sid, "attachment_ocr_read",
                                  session.get("user_id"),
                                  {"filename": filename, "uid": email_meta["uid"]})
    except Exception as e:
        logger.error(f"Textract error: {e}")
        extracted_text = "Sorry, we could not read this attachment."

    twiml = twiml_gather_dtmf(
        prompt=(
            f"Reading attachment: {filename}. "
            f"{extracted_text} "
            "Press 1 to return to the email or 0 for main menu."
        ),
        action_url=f"{BASE}/menu/post-action",
        timeout=30,
    )
    return Response(content=twiml, media_type=XML)
