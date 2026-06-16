"""
app/routers/calls.py
Entry-point webhook: POST /incoming-call
Call recording status callback: POST /recording-status
Health check: GET /health
"""
import logging

import boto3
import httpx
from fastapi import APIRouter, Request, Depends
from fastapi.responses import Response, JSONResponse
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from twilio.twiml.voice_response import VoiceResponse

from app.core.config import get_settings
from app.core.logging_setup import persist_call_event
from app.core.redis_client import delete_session
from app.models.database import get_db, CallSession
from app.services.twiml_builder import DEFAULT_VOICE
from app.core.twilio_security import validate_twilio_signature

settings = get_settings()
router = APIRouter(tags=["calls"])
logger = logging.getLogger(__name__)
XML = "text/xml"
BASE = settings.BASE_URL


# ── Health check ──────────────────────────────────────────────────────────────
@router.get("/health")
async def health():
    return JSONResponse({"status": "ok", "service": "voice-email-assistant"})


# ── /incoming-call ────────────────────────────────────────────────────────────
@router.post("/incoming-call")
async def incoming_call(request: Request, db: AsyncSession = Depends(get_db)):
    """
    Primary Twilio webhook. Every inbound call starts here.
    Validates signature → announces recording → routes to auth.
    """
    await validate_twilio_signature(request)

    form = await request.form()
    call_sid = form.get("CallSid", "unknown")
    caller = form.get("From", "unknown")

    logger.info(f"Incoming call: CallSid={call_sid} From={caller}")

    r = VoiceResponse()

    # Legal recording notice (required in many jurisdictions)
    r.say(
        "This call may be recorded for quality purposes.",
        voice=DEFAULT_VOICE,
        language="en-US",
    )

    # Enable call recording (download to S3 via /recording-status webhook)
    if settings.is_production:
        r.record(
            recording_status_callback=f"{BASE}/recording-status",
            recording_status_callback_method="POST",
            transcribe=False,
            max_length=3600,
        )

    # Route to auth flow
    r.redirect(f"{BASE}/auth/check", method="POST")

    return Response(content=str(r), media_type=XML)


# ── /call-status (optional) ───────────────────────────────────────────────────
@router.post("/call-status")
async def call_status(request: Request, db: AsyncSession = Depends(get_db)):
    """Twilio fires this when a call ends. Clean up session."""
    form = await request.form()
    call_sid = form.get("CallSid", "")
    call_status = form.get("CallStatus", "")
    call_duration = form.get("CallDuration", "0")

    logger.info(f"Call ended: {call_sid} status={call_status} duration={call_duration}s")

    # Update call_sessions record
    await db.execute(
        update(CallSession)
        .where(CallSession.call_sid == call_sid)
        .values(
            ended_reason=call_status,
            duration_seconds=int(call_duration) if call_duration.isdigit() else None,
        )
    )
    await db.commit()

    # Clean up Redis session
    await delete_session(call_sid)

    return Response(content="", status_code=204)


# ── /recording-status ─────────────────────────────────────────────────────────
@router.post("/recording-status")
async def recording_status(request: Request, db: AsyncSession = Depends(get_db)):
    """
    Twilio fires this when recording is ready.
    Downloads the MP3 and stores it in S3.
    """
    form = await request.form()
    call_sid = form.get("CallSid", "")
    recording_sid = form.get("RecordingSid", "")
    recording_url = form.get("RecordingUrl", "")
    status = form.get("RecordingStatus", "")

    if status != "completed" or not recording_url:
        return Response(content="", status_code=204)

    logger.info(f"Recording ready: {recording_sid} for call {call_sid}")

    try:
        # Download from Twilio
        async with httpx.AsyncClient(
            auth=(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN),
            timeout=60,
        ) as client:
            resp = await client.get(f"{recording_url}.mp3")
            if resp.status_code != 200:
                logger.error(f"Failed to download recording: {resp.status_code}")
                return Response(content="", status_code=204)
            audio_bytes = resp.content

        # Upload to S3
        s3_key = f"recordings/{call_sid}/{recording_sid}.mp3"
        s3 = boto3.client(
            "s3",
            region_name=settings.AWS_REGION,
            aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
            aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
        )
        s3.put_object(
            Bucket=settings.S3_RECORDINGS_BUCKET,
            Key=s3_key,
            Body=audio_bytes,
            ContentType="audio/mpeg",
            ServerSideEncryption="AES256",
        )

        s3_url = f"s3://{settings.S3_RECORDINGS_BUCKET}/{s3_key}"

        # Update DB
        await db.execute(
            update(CallSession)
            .where(CallSession.call_sid == call_sid)
            .values(recording_url=s3_url, twilio_recording_sid=recording_sid)
        )
        await db.commit()

        # Delete from Twilio to save storage costs
        from twilio.rest import Client as TwilioClient
        tc = TwilioClient(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
        tc.recordings(recording_sid).delete()

        logger.info(f"Recording saved to {s3_url}")

    except Exception as e:
        logger.error(f"Recording pipeline error: {e}")
        import sentry_sdk
        sentry_sdk.capture_exception(e)

    return Response(content="", status_code=204)
