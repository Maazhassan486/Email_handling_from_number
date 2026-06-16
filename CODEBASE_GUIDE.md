# Voice Email Assistant - Codebase Guide

This document is a deep walkthrough of every file in the codebase.

## 1. High-level Overview

The application is a phone-only email client. A user calls a Twilio number, authenticates by PIN, and manages email entirely by voice.

The "brain" of the call is a small state machine. Every Twilio webhook hands off to the next URL via TwiML redirects, and per-call state is kept in Redis under the CallSid key.

### The four moving pieces

| Piece | Role |
|---|---|
| FastAPI app | Receives Twilio webhooks, returns TwiML XML |
| Redis | Holds per-call session state (TTL 30 min) keyed by CallSid |
| Postgres | Permanent user data, call audit log, email metadata |
| External APIs | Twilio (telephony), Groq (Whisper STT + LLaMA LLM), Zoho (mailbox + IMAP/SMTP), AWS (S3, Textract), Sentry |

### How a call becomes code

1. User dials the Twilio number.
2. Twilio POSTs to `/incoming-call`. Our handler returns TwiML XML telling Twilio to "say something, then redirect to `/auth/check`".
3. Twilio actually plays the speech to the caller, then POSTs to `/auth/check`.
4. That handler reads form fields (`CallSid`, `From`, `Digits`, `SpeechResult`, `RecordingUrl`), updates Redis session, and returns more TwiML — which is usually `Gather` (collect digits/speech) or `Record` (audio).
5. Repeat until `Hangup`.

Every endpoint in the project follows this same pattern: read form, look up Redis session, do work, return TwiML.

---

## 2. Important Inconsistency to Know About

**`app/main.py` does this:**

```python
from app.routers import calls, registration, auth, menu
```

But on disk:

- `app/routers/` only contains `calls.py` and an empty `__init__.py`.
- `auth.py`, `menu.py`, and `registration.py` actually live in `app/health/`.

The app will fail at import time. Either the imports in `main.py` need to be changed to `from app.health import ...` and the routers folder kept for `calls`, or — more likely the intended fix — those three files should be moved from `app/health/` to `app/routers/` (the folder name `health` is a leftover; the docstrings in those files all read `app/routers/...`).

When reading this guide, treat `app/health/auth.py` etc. as the auth/menu/registration routers.

---

## 3. Project Layout

```
voice-email-assistant/
  app/
    main.py                    FastAPI factory + lifespan
    core/
      config.py                Pydantic settings (loads .env)
      redis_client.py          Async Redis pool + session helpers
      logging_setup.py         JSON logging + Sentry + call event logger
      twilio_security.py       X-Twilio-Signature validator
    models/
      database.py              SQLAlchemy async models + engine
    adapters/
      zoho_adapter.py          IMAP/SMTP + Zoho admin API + EmailAdapter base
    services/
      user_service.py          User CRUD, PIN hash, lockout, registration
      groq_service.py          Whisper STT, LLaMA LLM, OTP regex
      twiml_builder.py         All TwiML response helpers
    routers/
      calls.py                 /incoming-call, /call-status, /recording-status, /health
    health/                    *** misnamed - these are routers ***
      auth.py                  /auth/check, /auth/verify-pin, /auth/set-new-pin, ...
      registration.py          /register/start ... /register/create
      menu.py                  /menu/main, /menu/inbox, /menu/reply, /menu/compose, ...
  tests/test_core.py
  Dockerfile
  docker-compose.yml
  requirements.txt
  env.example
  README.md
  CODEBASE_GUIDE.md            <- this file
```

---

## 4. Entry Point - `app/main.py`

```python
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.core.config import get_settings
from app.core.logging_setup import setup_logging, setup_sentry
from app.models.database import create_all_tables
from app.routers import calls, registration, auth, menu
```

Standard FastAPI imports plus our internal modules.

```python
settings = get_settings()
```

`get_settings()` is `@lru_cache`'d in `config.py` — Settings is created once and reused everywhere.

### `lifespan(app)`

A FastAPI lifespan context manager. Code before `yield` runs at startup, code after runs at shutdown.

- `setup_logging()` configures Python logging (JSON in production, simple in dev).
- `setup_sentry()` initializes Sentry if `SENTRY_DSN` is set.
- `await create_all_tables()` creates Postgres tables if missing (idempotent — safe on every boot).
- Two log lines confirm boot.
- After `yield` we close the Redis client cleanly.

### `create_app()`

Builds the `FastAPI` instance:

- `docs_url="/docs"` only in non-production (security).
- CORS allows everything in development, nothing in production.
- Registers four routers: `calls`, `registration`, `auth`, `menu`.

### `if __name__ == "__main__"`

Lets you run `python -m app.main`, which boots uvicorn directly with reload in dev.

---

## 5. Configuration - `app/core/config.py`

Uses `pydantic-settings` to load values from environment variables (or `.env`).

Notable settings:

- `ENV` — switches dev/prod behavior (CORS, docs, signature validation).
- `BASE_URL` — the public URL Twilio reaches. Every TwiML redirect is built from this.
- `TWILIO_*` — Account SID, Auth Token, the phone number callers dial.
- `GROQ_API_KEY` — used for Whisper (STT) and LLaMA (LLM).
- `ZOHO_*` — admin OAuth client + refresh token (for creating mailboxes), and IMAP/SMTP host/port for individual users.
- `DATABASE_URL` — async Postgres URL (`postgresql+asyncpg://...`).
- `REDIS_URL` — Redis connection string.
- `AWS_*`, `S3_RECORDINGS_BUCKET` — for call-recording archive + Textract OCR.
- `FERNET_KEY` — symmetric key for encrypting Zoho app passwords (Phase 2).
- `SENTRY_DSN` — error monitoring.
- Phase 3 placeholders: Google, Microsoft, Telnyx (unused in Phase 1).

`is_production` is a derived boolean used by other modules to decide whether to enable recording, signature validation, etc.

`@lru_cache()` on `get_settings()` makes the Settings object effectively a singleton.

---

## 6. Redis & Sessions - `app/core/redis_client.py`

A single async Redis pool is created lazily on first use:

```python
_redis_client: Optional[aioredis.Redis] = None

async def get_redis() -> aioredis.Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = aioredis.from_url(settings.REDIS_URL, ...)
    return _redis_client
```

`max_connections=50` caps concurrent connections.

### Sessions

Per-call state lives in Redis under the key `session:<CallSid>` with `SESSION_TTL = 1800` seconds (30 minutes). Each interaction refreshes the TTL.

- `create_session(call_sid, data)` — `SETEX` JSON-encoded dict.
- `get_session(call_sid)` — `GET`, `json.loads`, return None on miss.
- `update_session(call_sid, updates)` — read, dict-merge, write back, reset TTL.
- `delete_session(call_sid)` — call ended.
- `refresh_session_ttl(call_sid)` — touch only.

Keeping state in Redis (not Python memory) is what makes the app horizontally scalable — any container can serve any HTTP request mid-call.

### PIN-reset OTP

`pin_reset:<phone>` keys hold a 6-digit OTP for 10 minutes (`PIN_RESET_TTL = 600`). Used by the SMS recovery flow in `auth.py`.

### Rate limiting

`check_call_rate_limit(phone, max_calls=10)`:

- `INCR rate:<phone>`
- If first hit, set 1-hour expiry.
- Returns `True` if count is within the limit, else `False`.

A simple sliding window — good enough to reject runaway dialers.

---

## 7. Logging & Sentry - `app/core/logging_setup.py`

### `setup_logging()`

Uses `logging.config.dictConfig` to define:

- `simple` formatter — colon/dash human-readable (development).
- `json` formatter — single-line JSON friendly to CloudWatch/Datadog (production).
- `console` handler picks the formatter based on `ENV`.
- A dedicated `call_events` logger that does not propagate to root, so it can be routed independently.
- Suppresses the very chatty `uvicorn.access` logger to WARNING.

### `setup_sentry()`

If `SENTRY_DSN` is set, init Sentry SDK with FastAPI + SQLAlchemy integrations and a 20% trace sample rate.

### `log_event(call_sid, event_type, user_id, payload)`

Synchronous helper. Builds a standard event dict with timestamp, writes it to the `call_events` logger as JSON, and returns it. Security note in the docstring: never put raw PINs, tokens, or full email bodies in `payload`.

### `persist_call_event(db, call_sid, event_type, user_id, payload)`

Async helper used everywhere. It:
1. Calls `log_event(...)` for structured log output.
2. Inserts a row into the `call_events` Postgres table (audit log).
3. Commits.

The lazy import inside the function avoids a circular import (`logging_setup` -> `database` -> `config`).

---

## 8. Twilio Signature Validation - `app/core/twilio_security.py`

```python
_validator = RequestValidator(settings.TWILIO_AUTH_TOKEN)
```

Twilio signs every webhook with HMAC-SHA1 of the URL plus form params, using your auth token as the key. The header is `X-Twilio-Signature`.

`validate_twilio_signature(request)`:

- In dev with no auth token, skip (so you can curl your app locally).
- Otherwise, read header + URL + form params, validate.
- On mismatch, log + raise `HTTPException(403)`.

This is called explicitly at the start of `/incoming-call`. It is NOT applied to every route — only the entry point is signature-checked. Once we are inside a call, we trust the `CallSid` because the session would not exist in Redis without going through the validated entry.

---

## 9. Database Models - `app/models/database.py`

### Engine and session

```python
engine = create_async_engine(
    settings.DATABASE_URL, pool_size=20, max_overflow=10,
    pool_pre_ping=True, echo=(settings.ENV == "development"),
)
AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
```

- `pool_pre_ping=True` — validates connections before handing them out (defends against killed Postgres connections).
- `expire_on_commit=False` — keeps ORM attributes loaded after commit, so handlers can keep using the object.

### `get_db()` dependency

```python
async def get_db():
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()
```

This is the FastAPI `Depends(get_db)` pattern — every endpoint that needs DB receives a session that auto-closes.

### Tables

`Base = DeclarativeBase` is the SQLAlchemy 2.x base class.

**`users`** - the heart of the system.

| Column | Notes |
|---|---|
| `id` UUID | PK |
| `phone_number` String(20) | unique, indexed — looked up on every call |
| `pin_hash` String(128) | bcrypt hash; never store raw PIN |
| `pin_failed_attempts` Integer | counter for lockout |
| `pin_locked_until` DateTime | when set & in future, account is locked |
| `email_address` String(255) | unique — the Zoho mailbox we created for them |
| `display_name` | shown in greetings ("Welcome back, Jane") |
| `sms_recovery_number` | optional SMS-OTP recovery target |
| `tenant_id` | Phase 2 multi-tenant; nullable today |
| `account_type` | "personal" today, "business" for Phase 2 |
| `is_active`, `created_at`, `last_call_at` | standard housekeeping |

Relationships: `call_sessions` and `emails` collections.

**`tenants`** - Phase 2 schema baked in early (cheaper than migrating later). Just id, name, subdomain, admin user FK.

**`external_accounts`** - Phase 3 schema. Will hold Gmail/Outlook/Yahoo/IMAP per-user credentials with encrypted OAuth tokens.

**`call_sessions`** - one row per Twilio call.

| Column | Notes |
|---|---|
| `call_sid` | unique, indexed; primary join key for events |
| `user_id` | nullable (calls from new numbers haven't matched a user yet) |
| `caller_number`, `started_at`, `ended_at`, `duration_seconds` | basic call metadata |
| `recording_url` | S3 URL after `/recording-status` finishes |
| `twilio_recording_sid` | Twilio-side ID; we delete from Twilio after copying to S3 |
| `ended_reason` | from Twilio's CallStatus |

**`call_events`** - per-event audit log. Generic `payload` JSONB column lets each event type stash whatever context makes sense (subject, attempt count, partial OTP, etc.). Two relationships are wired manually because we join on `call_sid` (a string) rather than a UUID FK.

**`emails`** - lightweight metadata cache. We store IDs, sender, subject, dates — never raw bodies (privacy + size). The body is fetched live from IMAP when needed.

### `create_all_tables()`

Idempotent `CREATE TABLE IF NOT EXISTS ...`. Called from the lifespan startup. In production you'd switch to Alembic migrations; for Phase 1 this is fine.

---

## 10. Email Adapter - `app/adapters/zoho_adapter.py`

### Data classes

`EmailMeta` is the lightweight header tuple (uid, sender, subject, date, read flag, attachment flag).

`EmailMessage` is the full thing including the plain-text body and a list of `(filename, bytes)` attachments.

### `EmailAdapter` (abstract)

Defines the five operations every provider adapter must support:

- `get_inbox(limit)` -> list of `EmailMeta`
- `get_message(uid)` -> `EmailMessage`
- `send(to, subject, body, reply_to_uid)`
- `delete(uid)`
- `mark_read(uid)`

Phase 3 will add `GmailAdapter`, `OutlookAdapter`, etc. that implement the same interface.

### `ZohoAdapter`

Constructor takes the user's email + their Zoho **app-specific password** (not the admin password — generated per mailbox in Zoho's web UI).

`html2text.HTML2Text()` is configured to ignore links/images so HTML emails get cleanly stripped to plain text for TTS reading.

Every IMAP/SMTP operation in this class is **synchronous** and runs inside `run_in_executor(None, ...)` — that hands it to the default `ThreadPoolExecutor` so it doesn't block the asyncio loop. This is the pragmatic way to use the stdlib `imaplib`/`smtplib` from async code.

#### `_imap_connect()`

Opens an IMAP4_SSL connection with `ssl.create_default_context()`, logs in with the user's app password, returns the connection.

#### `_sync_get_inbox(limit)`

1. Login + select INBOX.
2. `SEARCH ALL` for all UIDs, `SEARCH UNSEEN` for unread set.
3. Reverse the UIDs (newest first), take the first `limit`.
4. For each one:
   - `FETCH (RFC822.HEADER)` and parse with `email.message_from_bytes`.
   - Pull `From`, `Subject`, `Date`, decoding RFC 2047 headers if needed.
   - `FETCH (BODYSTRUCTURE)` and look for the words "attachment" or "application/" to decide if there's an attachment (heuristic, but cheap and works for the common case).
5. Build `EmailMeta` objects.
6. Logout.

Errors are caught, logged, sent to Sentry, and return an empty list.

#### `_sync_get_message(uid)`

1. Login + select INBOX.
2. `FETCH (RFC822)` for the full message.
3. If multipart, walk parts:
   - parts with `Content-Disposition: attachment` -> append to `attachments` list and set `has_attachment`.
   - first `text/plain` -> use as body.
   - else first `text/html` -> convert to plain text via html2text.
4. If single-part, decode payload (HTML if needed).
5. `STORE +FLAGS \Seen` to mark read.
6. Build and return `EmailMessage`.

#### `_sync_send(to, subject, body)`

Standard `smtplib`:

```python
msg = MIMEMultipart()
msg["From"] = self.email_address
msg["To"] = to
msg["Subject"] = subject
msg.attach(MIMEText(body, "plain"))
with smtplib.SMTP(host, port) as server:
    server.starttls()
    server.login(self.email_address, self.app_password)
    server.send_message(msg)
```

#### `_sync_delete(uid)`

`STORE +FLAGS \Deleted` then `EXPUNGE` to actually remove from the server (without expunge, deletion is a soft flag).

#### `_decode_header(raw)`

RFC 2047 lets you encode non-ASCII bytes in headers ("=?utf-8?b?...?="). `email.header.decode_header` returns a list of `(part, charset)` tuples that we decode and join.

### Zoho admin API helpers

`get_zoho_admin_token()` exchanges your long-lived `ZOHO_ADMIN_REFRESH_TOKEN` for a short-lived access token via the OAuth refresh-token grant.

`create_zoho_mailbox(display_name, account_name)` POSTs to Zoho's organization API to create a new user mailbox under your verified domain. The password we set is `secrets.token_hex(16)` — random, the user never needs it because they only use the app-specific password (generated separately).

Status code handling:
- `200` -> return JSON.
- `409` -> mailbox name already taken; raise `ValueError` so the caller can try a numeric suffix.
- everything else -> `RuntimeError`.

### `get_adapter(user)`

Today it always returns a `ZohoAdapter`. In Phase 3 it'll inspect `user.external_accounts` and pick the right adapter class.

> Note: in the menu router, `_get_adapter` reads `app_password` from the **session** dict, not from the user record. The README acknowledges this — for Phase 1 the app password should be stored encrypted alongside the user (Fernet) and decrypted into the session at login time.

---

## 11. User Service - `app/services/user_service.py`

Stateless functions on the `users` table. Constants up top:

```python
MAX_PIN_ATTEMPTS = 5
LOCKOUT_MINUTES = 15
```

### Lookups

`get_user_by_phone(db, phone)` — `SELECT ... WHERE phone_number = ? AND is_active = TRUE`. Returns User or None.

`get_user_by_id(db, user_id)` — by UUID.

### PIN utilities

`hash_pin(pin)` — bcrypt with `gensalt(rounds=12)`. Cost factor 12 is slow enough to deter brute force but fast enough for a phone interaction (~100ms).

`verify_pin(entered, stored_hash)` — `bcrypt.checkpw`, which is constant-time so timing attacks can't reveal correct prefixes.

### Lockout

`is_locked_out(user)` returns `(bool, unlock_time)` based on `pin_locked_until` being in the future.

`record_failed_pin(db, user)`:

1. `new_count = old + 1`.
2. If we hit `MAX_PIN_ATTEMPTS`, compute `locked_until = now + LOCKOUT_MINUTES`.
3. UPDATE the user row with both fields.
4. Return new count.

`clear_pin_failures(db, user)` — on success, zero the counter, clear lock, set `last_call_at`.

`update_user_pin(db, user, new_pin)` — change PIN (via reset flow), zero counter, clear lock.

### Email-address generation

`generate_email_address(display_name, existing_emails)`:

1. Lowercase, strip, replace spaces with dots.
2. Keep only alphanumerics and dots.
3. Try `john.doe@domain`, then `john.doe2@domain` ... up to `john.doe99@domain`.
4. Final fallback: 4-digit random suffix.

### `create_user(...)`

Inserts a new User row, hashes the PIN, commits, refreshes (so the auto-generated UUID/timestamps come back populated), logs.

---

## 12. Groq Service - `app/services/groq_service.py`

```python
_groq_semaphore = asyncio.Semaphore(20)
groq_client = AsyncGroq(api_key=settings.GROQ_API_KEY)
```

A 20-slot semaphore gates all Groq calls so 50 concurrent phone calls don't blow past Groq's rate limit.

### `transcribe_audio(audio_bytes, format)`

1. Acquire semaphore.
2. Write bytes to a `NamedTemporaryFile` (Whisper requires a file-like with a name).
3. POST to Groq Whisper using `whisper-large-v3`, language=en, response_format="text".
4. Strip the result, log the first 100 chars, return.

Errors -> log -> Sentry -> return empty string. The empty string is the signal callers use to retry / hang up.

### `parse_email_address(raw_speech)`

Sends the spoken phrase to LLaMA 3.1 70B with a strict system prompt: convert spoken email to standard form ("at" -> "@", "dot" -> ".", etc.), return the email or "INVALID".

`temperature=0.0` for determinism. The result is regex-validated (`^[^@\s]+@[^@\s]+\.[^@\s]+$`) before being trusted.

### `parse_display_name(raw_speech)`

Same pattern — LLaMA 70B with a tight system prompt to capitalize a name properly. Returns `None` on "UNCLEAR" or sub-2-character output.

### `extract_verification_code(body)`

Pure regex, no LLM — fast and deterministic.

```
keywords = (verification|verify|code|otp|one-time|...|confirmation|token)
pattern  = keyword [up to 60 non-digit chars] (4-8 digit number)
```

Then a reversed pattern (digits then keyword). Returns the matched code or None.

This is what makes verification codes from Stripe/Google/etc. get read aloud at the start of the email instead of buried in a wall of TTS.

### `draft_email_body(transcript, context="")`

Sends the dictated transcript to LLaMA 70B with a system prompt asking it to fix punctuation/run-ons while preserving meaning. Returns the cleaned body, or falls back to the raw transcript on error.

`temperature=0.3` — small amount of variance, but mostly deterministic.

---

## 13. TwiML Builder - `app/services/twiml_builder.py`

### Background: TwiML

TwiML is XML that tells Twilio what to do on a call. The verbs we use:

- `<Say>` — text-to-speech (Polly.Joanna voice).
- `<Gather>` — collect DTMF (keypad) digits or speech.
- `<Record>` — record audio, then POST to a callback URL.
- `<Redirect>` — fetch another URL and follow its TwiML.
- `<Hangup>` — end the call.

Every handler returns one of these as a string with `media_type="text/xml"`.

### Constants

```python
DEFAULT_VOICE = "Polly.Joanna"   # AWS Polly via Twilio - female US English
DEFAULT_LANGUAGE = "en-US"
DTMF_TIMEOUT = 10                # seconds to wait for keypad
SPEECH_TIMEOUT = 3               # silence before STT cuts off
```

### Helpers

`twiml_say(text)` — speak text + hangup. One-shot terminal response.

`twiml_gather_dtmf(prompt, action_url, num_digits, timeout, finish_on_key)`

Builds:

```xml
<Response>
  <Gather numDigits=N action=URL method=POST timeout=T finishOnKey=#>
    <Say>prompt</Say>
  </Gather>
  <Redirect>URL</Redirect>
</Response>
```

The trailing `<Redirect>` is the fallback: if the user doesn't press anything, Twilio falls through to the redirect, looping back to the same handler.

`twiml_gather_speech(prompt, action_url, timeout, language)`

Same shape but with `input="speech"`. Twilio does a quick STT on the result and POSTs `SpeechResult` form field. We use this for short answers ("say your name") — for longer answers (email body) we record raw audio and run our own Whisper STT (more accurate).

`twiml_record_speech(prompt, action_url, max_length, finish_on_key)`

Says the prompt, then `<Record>`. Twilio gives us a `RecordingUrl` we can download. `transcribe=False` because we use Groq Whisper instead of Twilio's transcription.

`twiml_redirect(url)` — wrap a `<Redirect>` in a `<Response>`.

`twiml_hangup(message="")` — optional Say + Hangup.

`twiml_pause_say(text, pause_before, pause_after, action_url)` — Say with optional pauses + optional final redirect.

`speak_digits_slowly("482910")` -> `"4  8  2  9  1  0"` — double-space between digits forces TTS to read each one. Used for OTP readout.

`spell_email("john.doe@x.com")` -> `"j  o  h  n  dot  d  o  e  at  x  dot  c  o  m"` — used when announcing the new account email so the user can write it down.

`relative_time(dt)` — converts a datetime into "just now", "5 minutes ago", "2 hours ago", "yesterday", "5 days ago". Handles tz-naive inputs by assuming UTC.

---

## 14. Calls Router - `app/routers/calls.py`

This is the public entry point. Everything else is internal redirects.

### `GET /health`

Returns `{"status": "ok", "service": "voice-email-assistant"}`. Used by load balancers.

### `POST /incoming-call` (Twilio webhook)

1. `validate_twilio_signature(request)` — 403 if invalid.
2. Read `CallSid` and `From` from the form.
3. Build a `VoiceResponse`:
   - Say "This call may be recorded for quality purposes." (legal compliance).
   - In production only, start `<Record>` with `recording_status_callback=/recording-status`. We record the **whole call** for audit. `max_length=3600` = 1 hour ceiling.
   - `<Redirect>` to `/auth/check`.
4. Return as `text/xml`.

### `POST /call-status`

Twilio fires this when the call ends. We:

1. UPDATE `call_sessions` row with `ended_reason` (CallStatus) and `duration_seconds`.
2. `delete_session(call_sid)` to free the Redis entry.
3. Return 204.

### `POST /recording-status`

Twilio fires this when a recording is ready.

1. Skip unless `RecordingStatus == "completed"`.
2. Download the MP3 from Twilio (using basic auth = SID + auth token).
3. Upload to S3 at `recordings/{call_sid}/{recording_sid}.mp3` with `ServerSideEncryption=AES256`.
4. UPDATE `call_sessions` with the `s3://...` URL and `twilio_recording_sid`.
5. Delete the recording from Twilio (saves storage costs — Twilio charges per minute stored).
6. Return 204.

Errors are caught and reported to Sentry but don't fail the webhook (Twilio retries are not what we want here).

---

## 15. Auth Router - `app/health/auth.py` (intended `app/routers/auth.py`)

Prefix `/auth`. Drives the PIN entry flow plus PIN-reset-via-SMS flow.

### `POST /auth/check`

Called immediately after `/incoming-call`. Decides what happens next based on the caller's number.

1. **Rate limit**: `check_call_rate_limit(caller_number)` — if false, hangup with "Too many calls".
2. **Audit row**: Insert a `CallSession` row keyed by `CallSid`.
3. **Lookup user** by `From` number.
4. Branch:
   - **No user** -> redirect to `/register/start` (new caller flow).
   - **Locked** (`pin_locked_until` in future) -> Gather a digit; if user has SMS recovery, prompt "Press 1 to receive a PIN reset code". Logs `account_locked` event.
   - **Existing user** -> seed Redis session with `authed: False`, `step: "pin_entry"`, then Gather PIN (6 digits, `#` to finish, 15s timeout).

If a pending `pin_reset:<phone>` OTP exists in Redis (from a previous lockout), the prompt offers to use it.

### `POST /auth/verify-pin`

Receives the entered `Digits`.

1. Look up Redis session — if missing, hangup ("Session expired").
2. Re-fetch user.
3. Check OTP first: if `digits == otp` (where `otp = get_pin_reset_otp(...)`), accept the reset, delete the OTP (single-use), redirect into the PIN-reset flow (`/auth/set-new-pin`).
4. Else `verify_pin(digits, user.pin_hash)`:
   - **Match** -> `clear_pin_failures`, set `authed=True` in session, log `pin_success`, redirect to `/menu/main`.
   - **No match** -> increment in-session counter, persist `pin_fail` event, call `record_failed_pin` to bump DB counter:
     - If new count >= 5, send a 6-digit OTP via Twilio SMS to `sms_recovery_number` (if set), `store_pin_reset_otp`, hangup with explanation.
     - Else re-prompt with attempts remaining.

The session counter and the DB counter exist in parallel because Redis is per-call (resets on hangup) but the DB counter persists across calls.

### `POST /auth/locked-action`

Handles the keypress on the "your account is locked" screen. If `1`, send the SMS OTP and hangup with "call back when you have it". Else hangup ("Goodbye").

### `POST /auth/set-new-pin`

Receives the new PIN. Validates length >= 4. Stores in session as `new_pin_pending`. Gathers a confirm.

### `POST /auth/confirm-new-pin`

Compares to `new_pin_pending`. If mismatch, send back to `/auth/set-new-pin`. If match, `update_user_pin`, set `authed=True` and `step=menu`, log `pin_reset_complete`, redirect to `/menu/main`.

### `_twilio_client()`

Lightweight factory that builds a fresh `twilio.rest.Client` for SMS API calls.

---

## 16. Registration Router - `app/health/registration.py` (intended `app/routers/registration.py`)

Prefix `/register`. New-user flow. Designed for callers with no app and no browser, so every step is recorded carefully.

### `POST /register/start`

Greets the caller, creates a fresh Redis session with `authed=False`, `step="registration_name"`, and starts a speech Gather: "say your first and last name".

### `POST /register/collect-name`

1. `SpeechResult` is the Twilio-side STT.
2. If empty, increment attempts. After 3 misses, hangup. Else re-ask.
3. Run the spoken phrase through `parse_display_name` (LLaMA cleans it up).
4. If LLM returns nothing, fallback to `.title()` of the raw speech.
5. Store as `pending_name`, set `step="registration_name_confirm"`.
6. Gather DTMF: "I heard {name}. Press 1 to confirm or 2 to retry."

### `POST /register/confirm-name`

If `1`, gather DTMF for the PIN (4-6 digits + `#`). Else loop back to name collection.

### `POST /register/collect-pin`

If <4 digits, re-prompt. Else stash `pending_pin` in Redis, gather a confirm.

### `POST /register/confirm-pin`

If digits don't match `pending_pin`, increment `reg_pin_attempts`. After 3 misses, restart at `/register/collect-pin`. If matches, set `pin_confirmed=True`, gather "Add a recovery number? 1 = yes, 2 = skip".

### `POST /register/recovery`

If `1`, gather a phone number (up to 15 digits, `#` to finish). Else set `sms_recovery=None` and redirect to `/register/create`.

### `POST /register/save-recovery`

Stores `sms_recovery` (with `+` prefix) and redirects to `/register/create`.

### `POST /register/create`

The big one. Final transactional step:

1. Pull `pending_name`, `pending_pin`, `caller_number`, `sms_recovery` from session.
2. Build base local part (lowercase, dots, alphanumerics only).
3. Query DB for existing emails matching `{base}%@domain` to find collisions.
4. Run `generate_email_address(...)` to pick the next free name.
5. **Create Zoho mailbox** with up to 3 retries (with exponential backoff). On 409 (taken), increment the local part and try again.
6. **Create the User row** via `user_service.create_user(...)`. This bcrypt-hashes the PIN inside.
7. Log `registration_complete` event.
8. Update session: `authed=True`, store `user_id`/`email_address`, **clear `pending_pin` and `pending_name`** (security — never keep raw PIN around).
9. Gather DTMF that announces the email and offers to repeat it (using `spell_email` so the caller can write it down letter by letter).

A TODO is marked: if DB user creation fails after Zoho mailbox creation, the mailbox should be rolled back (currently isn't).

### `POST /register/announce-email`

If user pressed `1`, re-spell. Else redirect to `/menu/main`.

---

## 17. Menu Router - `app/health/menu.py` (intended `app/routers/menu.py`)

Prefix `/menu`. The largest file. Drives the whole authenticated experience.

### Auth guard

```python
async def _require_auth(call_sid: str) -> Optional[dict]:
    session = await get_session(call_sid)
    if not session or not session.get("authed"):
        return None
    return session
```

Every handler calls this first. If it returns None, redirect to `/auth/check`. So even if a caller could somehow guess `/menu/...` URLs, they'd be bounced back to the auth flow.

### `_get_adapter(session)`

Returns a `ZohoAdapter` constructed from session's `email_address` and `zoho_app_password`. Note the README mentions you need to populate `zoho_app_password` either via DB lookup at auth time or as a column on `users`. As written in Phase 1 it's pulled from session — i.e. you must put it there in `/auth/verify-pin` (TODO).

### Main menu

`POST /menu/main` — gathers a key:
- 1 -> inbox
- 2 -> compose
- 3 -> sent (stub)
- 4 -> settings
- 0 -> repeat menu
- * -> hangup

`POST /menu/dispatch` - reads the digit and redirects.

### Inbox flow

`POST /menu/inbox`:

1. Auth check.
2. `adapter.get_inbox(limit=20)` (this hits IMAP via thread pool — can take a few seconds).
3. If empty, prompt to return to main.
4. Serialize emails to a JSON-safe list, store in session as `email_list` with `email_cursor=0`.
5. Persist `inbox_opened` event with unread/total counts.
6. Redirect to `/menu/read-header`.

`POST /menu/read-header`:

Reads the email at the current cursor. Format:

> "Email 3 of 20 (unread). From foo@bar.com. Subject: hello with attachment. Received 2 hours ago. Press 1 to read, 2 next, 3 delete, 4 reply, 0 main menu."

Edge case: if cursor goes past end, prompt with "end of inbox" options.

`POST /menu/email-action` - dispatches based on digit:
- 1 -> read body
- 2 -> next
- 3 -> delete confirm
- 4 -> reply
- 0 -> main menu

`POST /menu/next-email` - bumps cursor. Past end -> "no more emails" prompt.

`POST /menu/inbox-end` - 1 = jump back to first, anything else = main menu.

### Reading the body

`POST /menu/read-body`:

1. Look up the meta from session.
2. `adapter.get_message(uid)` — full fetch.
3. **Run `extract_verification_code(body)`**. If it finds an OTP, prepend it to the announcement (twice, so the caller doesn't miss it), and log a `verification_code_read` event with a partial-redacted code (`12****`).
4. Truncate body to 2000 chars (TTS limit).
5. If there's an attachment, append "Press 3 to have it read aloud."
6. Persist `email_read` event.
7. Gather: 1 reply / 2 delete / 3 read attachment / 4 next / 0 main.

`POST /menu/post-read-action` - dispatches.

### Delete

`POST /menu/delete-confirm` - "Press 1 to confirm deleting '{subject}'".

`POST /menu/delete-execute`:

1. If digit != 1, abort to read-header.
2. `adapter.delete(uid)`.
3. Pop from in-session list, adjust cursor.
4. Persist `email_delete` event.
5. Prompt to continue or main menu.

`POST /menu/post-delete` - 1 = back to read-header, else main.

### Reply

`POST /menu/reply` - speaks "recording your reply" and starts `<Record>` for up to 180s.

`POST /menu/reply-process`:

1. `recording_url` is the Twilio recording URL.
2. Download `{url}.mp3` with HTTP basic auth (Twilio creds).
3. Pipe into `transcribe_audio(bytes, "mp3")` (Groq Whisper).
4. If transcript empty, prompt to retry.
5. Run through `draft_email_body` (LLaMA polish).
6. Stash as `pending_reply_body`.
7. Gather: "You said: {polished}. 1 send, 2 re-record, 3 cancel."

`POST /menu/reply-retry` - 1 = back to /menu/reply, else read-header.

`POST /menu/reply-send`:

- 2 -> back to /menu/reply.
- 3 -> back to /menu/main.
- Otherwise: `adapter.send(to=meta["from"], subject=f"Re: {subject}", body=body)`. Persist `email_reply` event. On success, prompt for inbox/main; on failure, error message.

### Compose new email

Multi-step:

`POST /menu/compose-to` - speech gather "say the email address".

`POST /menu/compose-to-capture`:

1. `parse_email_address(speech)` -> validated email or None.
2. If None or empty, retry up to 3 times.
3. If parsed, store as `compose_to`, gather DTMF: "Sending to X. 1 confirm, 2 retry".

`POST /menu/compose-to-confirm` - 1 -> proceed to subject; else loop back.

`POST /menu/compose-subject` - speech gather, store as `compose_subject`, gather confirm.

`POST /menu/compose-subject-confirm` - 1 -> record body; else loop back to compose-to.

`POST /menu/compose-body`:

Same pattern as reply: download recording, transcribe via Groq, polish via LLaMA, store as `compose_body`. Then gather: "Ready to send. To/Subject/Message preview. 1 send, 2 edit, 3 cancel".

`POST /menu/compose-send`:

- 2 -> restart compose at /menu/compose-to.
- 3 -> /menu/main.
- Otherwise: `adapter.send(to, subject, body)`, persist `email_compose_sent`, prompt.

### Shared post-action

`POST /menu/post-action` - 1 = back to /menu/inbox, else /menu/main.

### Sent + Settings

`POST /menu/sent` - placeholder ("coming soon"). Real implementation would call IMAP with the SENT folder.

`POST /menu/settings` and `/menu/settings-dispatch` - gathers between change-PIN (-> `/auth/set-new-pin`) and update-recovery (TODO).

### Attachment OCR

`POST /menu/read-attachment`:

1. `adapter.get_message(uid)` - need attachment bytes.
2. Take `email_msg.attachments[0]`, a `(filename, bytes)` tuple.
3. `boto3.client("textract").detect_document_text(Document={"Bytes": file_bytes})`.
4. Concatenate all blocks where `BlockType == "LINE"` into a string, truncate to 2000.
5. Persist `attachment_ocr_read` event.
6. Gather: "Reading attachment {filename}. {text}. 1 back, 0 main."

Errors fall through to "Sorry, we could not read this attachment".

---

## 18. Tests - `tests/test_core.py`

Pure-unit tests, no external services needed.

- `test_pin_hash_and_verify` — round-trip a PIN; wrong PINs reject.
- `test_pin_hash_is_never_plain` — bcrypt output starts with `$2b$` and doesn't contain the raw PIN.
- `test_different_salts` — same PIN hashed twice produces different ciphertext (proves salting works).
- `test_extract_code_*` — five OTP-extraction cases (verification, OTP, passcode, none, digits-first).
- `test_spell_email`, `test_speak_digits_slowly` — TwiML string helpers produce expected substrings.
- `test_twiml_hangup_has_hangup`, `test_twiml_gather_has_gather` — XML contains expected verbs and URLs.
- `test_relative_time_*` — just-now / hours / days outputs.

Run with:

```bash
pytest tests/ -v
```

---

## 19. Container & Compose - `Dockerfile` + `docker-compose.yml`

### `Dockerfile`

- Base: `python:3.11-slim`.
- Installs `gcc` + `libpq-dev` (needed to build `psycopg`/`asyncpg` wheels on slim).
- `pip install -r requirements.txt`.
- Copies the source and runs uvicorn on port 8000.

### `docker-compose.yml`

Three services:

- **app** — built from local Dockerfile. Mounts `.` to `/app` for hot reload (dev only). Overrides DATABASE_URL/REDIS_URL to point at the compose-network names. Waits for postgres + redis to be healthy.
- **postgres** — `postgres:16-alpine`, healthcheck via `pg_isready`. Persistent volume `postgres_data`.
- **redis** — `redis:7-alpine` with AOF persistence. Healthcheck via `redis-cli ping`.

Local dev workflow:

```bash
docker compose up postgres redis -d
# Then run the app on the host with `python -m app.main` for nicer logs / debugging.
```

Or `docker compose up` for fully-containerized.

---

## 20. Dependencies - `requirements.txt`

| Package | Why we use it |
|---|---|
| fastapi, uvicorn[standard] | Async HTTP framework + server |
| python-multipart | Required for FastAPI to parse `application/x-www-form-urlencoded` from Twilio |
| twilio | Twilio REST client (SMS, recording deletion) and `twiml.voice_response.VoiceResponse` |
| asyncpg, sqlalchemy[asyncio] | Async Postgres |
| alembic | Migrations (not yet wired up) |
| redis[asyncio] | Sessions, OTP, rate limit |
| bcrypt | PIN hashing |
| aiosmtplib, aioimaplib | Async SMTP/IMAP (currently we still use stdlib sync via thread pool, but these are available for future migration) |
| html2text | HTML email -> plain text |
| httpx | Async HTTP client (Zoho admin API, Twilio recording downloads) |
| groq | Whisper STT + LLaMA LLM |
| boto3, botocore | AWS S3 + Textract |
| cryptography | Fernet (planned for Zoho app password encryption) |
| sentry-sdk[fastapi] | Error monitoring |
| python-dotenv, pydantic-settings, pydantic | Config loading + validation |
| python-jose[cryptography] | JWT (Phase 2) |
| email-validator | Email format validation |
| phonenumbers | E.164 validation/parsing |

---

## 21. Environment - `env.example`

Every required env var is listed and grouped. Copy to `.env` and fill in. Notable gotchas:

- `BASE_URL` must be reachable by Twilio (use ngrok in dev).
- `FERNET_KEY` is generated with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
- `ZOHO_ADMIN_REFRESH_TOKEN` is obtained one-off via the OAuth flow described in `README.md`.
- In production, do not use a `.env` file — wire env vars through AWS Secrets Manager.

---

## 22. End-to-End Walkthroughs

### A. First-time caller registration

```
Twilio dials /incoming-call
  -> say "may be recorded", record (prod), redirect /auth/check
/auth/check
  -> rate-limit OK, no user found, redirect /register/start
/register/start
  -> create Redis session, gather speech "say your name"
/register/collect-name
  -> LLaMA cleans name, save pending_name, gather DTMF confirm
/register/confirm-name (1)
  -> gather DTMF for PIN
/register/collect-pin (1234)
  -> save pending_pin, gather DTMF confirm
/register/confirm-pin (1234)
  -> gather "add SMS recovery? 1=yes 2=skip"
/register/recovery (2)
  -> redirect /register/create
/register/create
  -> generate email, retry-create Zoho mailbox, INSERT user, mark authed=True,
     clear pending_pin, gather "your email is X. 1 to repeat"
/register/announce-email (anything else)
  -> redirect /menu/main
```

### B. Returning user reads + replies to an email

```
/incoming-call -> /auth/check
  -> user found, not locked, gather PIN
/auth/verify-pin (correct)
  -> clear failures, authed=True, redirect /menu/main
/menu/main (1)
  -> /menu/dispatch -> /menu/inbox
/menu/inbox
  -> IMAP fetch 20 headers, store in session, redirect /menu/read-header
/menu/read-header
  -> announce "email 1 of 20 from X subject Y", gather DTMF
/menu/email-action (1)
  -> redirect /menu/read-body
/menu/read-body
  -> IMAP full message, scan for OTP regex, announce body, gather DTMF
/menu/post-read-action (1)
  -> redirect /menu/reply
/menu/reply
  -> say "recording your reply", <Record>
/menu/reply-process
  -> download mp3 from Twilio, Groq Whisper STT, LLaMA polish, gather confirm
/menu/reply-send (1)
  -> SMTP send via ZohoAdapter, persist event, prompt inbox/main
```

### C. Five wrong PIN attempts

```
/auth/verify-pin (wrong)
  -> attempts=1, prompt "4 attempts remaining"
... repeat 4 more times ...
/auth/verify-pin (5th wrong)
  -> attempts=5 == MAX_PIN_ATTEMPTS
  -> generate 6-digit OTP, store in Redis (TTL 10 min)
  -> Twilio SMS to user.sms_recovery_number
  -> set pin_locked_until = now+15min in DB
  -> hangup with explanation
... user gets SMS, calls back ...
/auth/check
  -> user is locked, has_otp=True, prompt with hint
/auth/verify-pin (OTP digits)
  -> matches stored OTP -> delete OTP -> redirect /auth/set-new-pin
/auth/set-new-pin
  -> validate length, gather confirm
/auth/confirm-new-pin
  -> if match, update_user_pin (which also clears lockout), redirect /menu/main
```

---

## 23. Security Posture

- Twilio signature validation on `/incoming-call`. Other endpoints rely on the `CallSid` -> Redis session mapping that only exists after a validated entry.
- bcrypt cost 12 for PIN hashing. Never logged, never written to DB raw, cleared from session immediately after use.
- Verification codes are only read aloud while `session.authed == True`.
- Rate limit 10 calls/hour/number.
- Recording -> S3 with `AES256` server-side encryption.
- `.env` files contain secrets and must not be committed; production should use AWS Secrets Manager.
- Sentry receives errors but should be filtered (`before_send`) to drop any field containing "pin", "password", "token" if you ever capture form data.

---

## 24. Where to Start Reading the Code

If you want to follow a single call from start to finish, read in this order:

1. `app/core/config.py` (one screen)
2. `app/core/redis_client.py` (sessions)
3. `app/services/twiml_builder.py` (so TwiML stops looking magical)
4. `app/main.py` (boot)
5. `app/routers/calls.py` (`/incoming-call`)
6. `app/health/auth.py` (`/auth/check`, `/auth/verify-pin`)
7. `app/health/registration.py` (full new-user flow)
8. `app/health/menu.py` (largest file - skim first, then read inbox + reply)
9. `app/adapters/zoho_adapter.py` (IMAP/SMTP details)
10. `app/services/groq_service.py` (STT + LLM)
11. `app/services/user_service.py` (CRUD + bcrypt)
12. `app/models/database.py` (schema)
13. `app/core/logging_setup.py` (event log)
14. `app/core/twilio_security.py` (signature)
15. `tests/test_core.py` (sanity checks)

That order traces the same path as a real phone call from "ring" to "hung up".









