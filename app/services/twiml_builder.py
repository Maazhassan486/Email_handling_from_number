"""
app/services/twiml_builder.py
Helpers for building Twilio Markup Language (TwiML) responses.
All voice responses go through here — keeps TTS voice consistent.

Voice: Polly.Joanna (female, US English) — change as needed.
"""
from twilio.twiml.voice_response import VoiceResponse, Gather, Say, Record, Redirect


DEFAULT_VOICE = "Polly.Joanna"
DEFAULT_LANGUAGE = "en-US"
DTMF_TIMEOUT = 10        # seconds to wait for keypad input
SPEECH_TIMEOUT = 3       # seconds of silence before STT cuts off


def say(text: str, voice: str = DEFAULT_VOICE) -> Say:
    return Say(text, voice=voice, language=DEFAULT_LANGUAGE)


def twiml_say(text: str) -> str:
    """Return a complete TwiML response that just speaks text and hangs up."""
    r = VoiceResponse()
    r.say(text, voice=DEFAULT_VOICE, language=DEFAULT_LANGUAGE)
    r.hangup()
    return str(r)


def twiml_gather_dtmf(
    prompt: str,
    action_url: str,
    num_digits: int = 1,
    timeout: int = DTMF_TIMEOUT,
    finish_on_key: str = "#",
) -> str:
    """
    Speak a prompt then collect keypad digits.
    action_url: where Twilio POSTs the collected Digits.
    """
    r = VoiceResponse()
    with r.gather(
        num_digits=num_digits,
        action=action_url,
        method="POST",
        timeout=timeout,
        finish_on_key=finish_on_key,
    ) as g:
        g.say(prompt, voice=DEFAULT_VOICE, language=DEFAULT_LANGUAGE)
    # If no input received, Twilio continues past Gather — redirect back
    r.redirect(action_url, method="POST")
    return str(r)


def twiml_gather_speech(
    prompt: str,
    action_url: str,
    timeout: int = SPEECH_TIMEOUT,
    language: str = DEFAULT_LANGUAGE,
) -> str:
    """
    Speak a prompt then collect voice input (speech-to-text by Twilio).
    NOTE: We use this for name collection only. For email body we use Twilio recording.
    """
    r = VoiceResponse()
    with r.gather(
        input="speech",
        action=action_url,
        method="POST",
        speech_timeout=timeout,
        language=language,
    ) as g:
        g.say(prompt, voice=DEFAULT_VOICE, language=DEFAULT_LANGUAGE)
    r.redirect(action_url, method="POST")
    return str(r)


def twiml_record_speech(
    prompt: str,
    action_url: str,
    max_length: int = 120,
    finish_on_key: str = "#",
) -> str:
    """
    Play a beep then record caller speech.
    Used for: email reply body, compose body.
    """
    r = VoiceResponse()
    r.say(prompt, voice=DEFAULT_VOICE, language=DEFAULT_LANGUAGE)
    r.record(
        action=action_url,
        method="POST",
        max_length=max_length,
        finish_on_key=finish_on_key,
        play_beep=True,
        transcribe=False,  # We do our own STT via Groq
    )
    return str(r)


def twiml_redirect(url: str) -> str:
    """Redirect to another TwiML endpoint."""
    r = VoiceResponse()
    r.redirect(url, method="POST")
    return str(r)


def twiml_hangup(message: str = "") -> str:
    """Optionally say a message then hang up."""
    r = VoiceResponse()
    if message:
        r.say(message, voice=DEFAULT_VOICE, language=DEFAULT_LANGUAGE)
    r.hangup()
    return str(r)


def twiml_pause_say(text: str, pause_before: float = 0.5, pause_after: float = 0.5,
                    action_url: str = None) -> str:
    """Say something with optional pauses, then optionally gather or redirect."""
    r = VoiceResponse()
    if pause_before:
        r.pause(length=int(pause_before))
    r.say(text, voice=DEFAULT_VOICE, language=DEFAULT_LANGUAGE)
    if pause_after:
        r.pause(length=int(pause_after))
    if action_url:
        r.redirect(action_url, method="POST")
    return str(r)


def speak_digits_slowly(digits: str) -> str:
    """
    Convert a string of digits into a TTS-friendly slow reading.
    e.g. "123456" → "1... 2... 3... 4... 5... 6"
    Uses SSML pauses if Polly is configured, else falls back to spaced text.
    """
    return "  ".join(list(digits))


def spell_email(email: str) -> str:
    """
    Convert email to TTS-readable spelling.
    e.g. "john.doe@example.com" → "j o h n dot d o e at example dot c o m"
    """
    result = []
    for char in email:
        if char == "@":
            result.append("at")
        elif char == ".":
            result.append("dot")
        elif char == "-":
            result.append("dash")
        elif char == "_":
            result.append("underscore")
        else:
            result.append(char)
    return "  ".join(result)


def relative_time(dt) -> str:
    """Human-friendly relative time for TTS. e.g. '2 hours ago', 'yesterday'."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        from datetime import timezone as tz
        dt = dt.replace(tzinfo=tz.utc)
    diff = now - dt
    seconds = int(diff.total_seconds())
    if seconds < 60:
        return "just now"
    elif seconds < 3600:
        m = seconds // 60
        return f"{m} minute{'s' if m > 1 else ''} ago"
    elif seconds < 86400:
        h = seconds // 3600
        return f"{h} hour{'s' if h > 1 else ''} ago"
    elif seconds < 172800:
        return "yesterday"
    else:
        d = seconds // 86400
        return f"{d} days ago"
