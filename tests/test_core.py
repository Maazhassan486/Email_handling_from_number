"""
tests/test_core.py
Unit tests for PIN hashing, OTP detection, TwiML builder, email parsing.
Run with: pytest tests/ -v
"""
import pytest
from unittest.mock import AsyncMock, patch

from app.services.user_service import hash_pin, verify_pin
from app.services.groq_service import extract_verification_code
from app.services.twiml_builder import (
    spell_email, relative_time, speak_digits_slowly,
    twiml_gather_dtmf, twiml_hangup,
)


# ── PIN hashing ───────────────────────────────────────────────────────────────
def test_pin_hash_and_verify():
    pin = "4829"
    hashed = hash_pin(pin)
    assert verify_pin(pin, hashed) is True
    assert verify_pin("0000", hashed) is False
    assert verify_pin("48290", hashed) is False


def test_pin_hash_is_never_plain():
    pin = "123456"
    hashed = hash_pin(pin)
    assert pin not in hashed
    assert hashed.startswith("$2b$")


def test_different_salts():
    pin = "9876"
    h1 = hash_pin(pin)
    h2 = hash_pin(pin)
    assert h1 != h2  # different salts each time


# ── OTP extraction ────────────────────────────────────────────────────────────
def test_extract_code_standard():
    body = "Your verification code is 482910. Do not share it."
    assert extract_verification_code(body) == "482910"


def test_extract_code_otp_keyword():
    body = "Use OTP 8823 to confirm your login."
    assert extract_verification_code(body) == "8823"


def test_extract_code_passcode():
    body = "Enter passcode: 1234 to continue."
    assert extract_verification_code(body) == "1234"


def test_extract_no_code():
    body = "Hello! Thanks for signing up. No codes here."
    assert extract_verification_code(body) is None


def test_extract_code_digits_first():
    body = "123456 is your confirmation code."
    assert extract_verification_code(body) == "123456"


# ── TwiML builder ─────────────────────────────────────────────────────────────
def test_spell_email():
    result = spell_email("john.doe@example.com")
    assert "at" in result
    assert "dot" in result


def test_speak_digits_slowly():
    result = speak_digits_slowly("482910")
    assert "4" in result
    assert "8" in result
    # Should have spaces between digits
    assert "  " in result or " " in result


def test_twiml_hangup_has_hangup():
    xml = twiml_hangup("Goodbye!")
    assert "<Hangup" in xml or "<HangUp" in xml.replace("HangUp", "Hangup")
    assert "Goodbye" in xml


def test_twiml_gather_has_gather():
    xml = twiml_gather_dtmf(
        prompt="Press 1",
        action_url="https://example.com/action",
    )
    assert "<Gather" in xml
    assert "https://example.com/action" in xml


# ── Relative time ─────────────────────────────────────────────────────────────
def test_relative_time_just_now():
    from datetime import datetime, timezone
    dt = datetime.now(timezone.utc)
    assert relative_time(dt) == "just now"


def test_relative_time_hours():
    from datetime import datetime, timezone, timedelta
    dt = datetime.now(timezone.utc) - timedelta(hours=3)
    result = relative_time(dt)
    assert "3 hours ago" in result


def test_relative_time_days():
    from datetime import datetime, timezone, timedelta
    dt = datetime.now(timezone.utc) - timedelta(days=5)
    result = relative_time(dt)
    assert "days ago" in result
