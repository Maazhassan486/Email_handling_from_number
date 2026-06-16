"""
app/core/twilio_security.py
Validate X-Twilio-Signature on every incoming webhook.
Prevents spoofed calls from hitting your endpoints.
"""
import logging
from fastapi import Request, HTTPException
from twilio.request_validator import RequestValidator

from app.core.config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)

_validator = RequestValidator(settings.TWILIO_AUTH_TOKEN)


async def validate_twilio_signature(request: Request) -> None:
    """
    Call this in route handlers (or as a dependency) to validate Twilio signatures.
    Skip in development when TWILIO_AUTH_TOKEN is not set.
    """
    if settings.ENV == "development" and not settings.TWILIO_AUTH_TOKEN:
        return  # Skip validation in local dev

    signature = request.headers.get("X-Twilio-Signature", "")
    url = str(request.url)
    form_data = await request.form()
    params = dict(form_data)

    if not _validator.validate(url, params, signature):
        logger.warning(f"Invalid Twilio signature for {url}")
        raise HTTPException(status_code=403, detail="Invalid Twilio signature")
