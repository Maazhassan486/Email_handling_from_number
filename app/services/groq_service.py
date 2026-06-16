"""
app/services/groq_service.py
Groq Whisper (STT) + Groq LLaMA 3.1 (LLM intent parsing).

For Phase 1 the LLM is used to:
  1. Parse and clean email address from voice input.
  2. Detect intent from short voice commands (e.g. "reply", "delete", "next").
  3. Generate natural reply drafts from transcribed speech.
"""
import asyncio
import logging
import re
import tempfile
from pathlib import Path
from typing import Optional

from groq import AsyncGroq

from app.core.config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)

# Semaphore to avoid hitting Groq rate limits under 50 concurrent calls
_groq_semaphore = asyncio.Semaphore(20)

groq_client = AsyncGroq(api_key=settings.GROQ_API_KEY)


# ── Speech-to-Text ────────────────────────────────────────────────────────────
async def transcribe_audio(audio_bytes: bytes, audio_format: str = "wav") -> str:
    """
    Send raw audio bytes to Groq Whisper. Returns transcript string.
    audio_format: 'wav', 'mp3', 'webm', etc.
    """
    async with _groq_semaphore:
        try:
            with tempfile.NamedTemporaryFile(suffix=f".{audio_format}", delete=False) as tmp:
                tmp.write(audio_bytes)
                tmp_path = tmp.name

            with open(tmp_path, "rb") as f:
                transcription = await groq_client.audio.transcriptions.create(
                    file=(Path(tmp_path).name, f.read(), f"audio/{audio_format}"),
                    model="whisper-large-v3",
                    response_format="text",
                    language="en",
                )

            Path(tmp_path).unlink(missing_ok=True)
            result = transcription.strip() if isinstance(transcription, str) else transcription.text.strip()
            logger.info(f"STT transcript: {result[:100]}")
            return result

        except Exception as e:
            logger.error(f"Groq STT error: {e}")
            import sentry_sdk
            sentry_sdk.capture_exception(e)
            return ""


# ── LLM: parse email address from speech ─────────────────────────────────────
async def parse_email_address(raw_speech: str) -> Optional[str]:
    """
    Convert spoken email address to valid format.
    e.g. "john dot doe at gmail dot com" → "john.doe@gmail.com"
    """
    async with _groq_semaphore:
        try:
            response = await groq_client.chat.completions.create(
                model="llama-3.1-70b-versatile",
                max_tokens=100,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "Convert spoken email address to standard format. "
                            "Rules: 'at' → '@', 'dot' → '.', 'dash' or 'hyphen' → '-', "
                            "'underscore' → '_'. Return ONLY the email address, nothing else. "
                            "If you cannot parse a valid email, return 'INVALID'."
                        ),
                    },
                    {"role": "user", "content": raw_speech},
                ],
                temperature=0.0,
            )
            result = response.choices[0].message.content.strip()
            # Validate it looks like an email
            if re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", result):
                return result
            return None
        except Exception as e:
            logger.error(f"Groq parse_email error: {e}")
            return None


# ── LLM: parse full name from speech ─────────────────────────────────────────
async def parse_display_name(raw_speech: str) -> Optional[str]:
    """
    Clean up a spoken name. Returns properly capitalized 'First Last'.
    """
    async with _groq_semaphore:
        try:
            response = await groq_client.chat.completions.create(
                model="llama-3.1-70b-versatile",
                max_tokens=50,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "Extract and properly capitalize a person's full name from their speech. "
                            "Return ONLY the name (e.g. 'John Doe'), nothing else. "
                            "If unclear, return 'UNCLEAR'."
                        ),
                    },
                    {"role": "user", "content": raw_speech},
                ],
                temperature=0.0,
            )
            result = response.choices[0].message.content.strip()
            if result == "UNCLEAR" or len(result) < 2:
                return None
            return result
        except Exception as e:
            logger.error(f"Groq parse_name error: {e}")
            return None


# ── LLM: detect OTP / verification code in email body ────────────────────────
def extract_verification_code(body: str) -> Optional[str]:
    """
    Pure regex — no LLM needed. Fast, cheap, reliable.
    Looks for 4-8 digit codes near verification keywords.
    """
    keywords = r"(verification|verify|code|otp|one-time|one time|passcode|confirm|confirmation|token)"
    pattern = rf"{keywords}[^0-9]{{0,60}}(\b\d{{4,8}}\b)"
    match = re.search(pattern, body, re.IGNORECASE)
    if match:
        return match.group(2)

    # Also try reversed: digits then keyword
    pattern2 = rf"(\b\d{{4,8}}\b)[^0-9]{{0,60}}{keywords}"
    match2 = re.search(pattern2, body, re.IGNORECASE)
    if match2:
        return match2.group(1)

    return None


# ── LLM: generate natural email body from voice transcript ────────────────────
async def draft_email_body(transcript: str, context: str = "") -> str:
    """
    Clean up a voice-composed email body. Fix punctuation, run-ons.
    Returns polished email text.
    """
    async with _groq_semaphore:
        try:
            response = await groq_client.chat.completions.create(
                model="llama-3.1-70b-versatile",
                max_tokens=500,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are editing a voice-to-email message. "
                            "The user dictated this email by phone. "
                            "Fix punctuation and sentence structure. "
                            "Keep the original meaning exactly. "
                            "Return ONLY the cleaned email body text, no subject, no greeting header."
                        ),
                    },
                    {"role": "user", "content": f"Voice transcript: {transcript}"},
                ],
                temperature=0.3,
            )
            return response.choices[0].message.content.strip()
        except Exception as e:
            logger.error(f"Groq draft_email error: {e}")
            return transcript  # Fall back to raw transcript
