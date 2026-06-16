# Voice-AI Email Assistant — Phase 1

A **phone-only email client**. Users call one Twilio number, authenticate by PIN, and manage email entirely by voice. No app, no browser, no smartphone required.

---

## What Phase 1 Covers (End-to-End Working)

| Feature | Status |
|---|---|
| New user registration (name + PIN + Zoho mailbox) | ✅ |
| PIN authentication with lockout (5 failures → 15 min lock) | ✅ |
| SMS PIN recovery via 6-digit OTP | ✅ |
| Read inbox — headers + full body | ✅ |
| Verification/OTP code detection and slow readout | ✅ |
| Reply to email (voice → Groq STT → send via SMTP) | ✅ |
| Compose new email (voice to address/subject/body) | ✅ |
| Delete email with confirmation | ✅ |
| Attachment OCR via AWS Textract | ✅ |
| Call event audit log (Sentry + structured logs) | ✅ |
| Call recording → S3 pipeline | ✅ (production only) |
| Rate limiting (10 calls/hour/number) | ✅ |
| Twilio signature validation | ✅ |

---

## Prerequisites — Get These First

Before writing a line of code, set up these accounts. Each one has a note on what specifically you need.

### 1. Twilio (telephony)
1. Sign up at [twilio.com](https://www.twilio.com) — use a **paid account** (free trial blocks some features)
2. Buy a phone number (this is the one number ALL your users call)
3. Note your **Account SID**, **Auth Token**, and **Phone Number**
4. Enable Media Streams: Twilio Console → Voice → Media Streams → Enable
5. Set the inbound call webhook to: `https://YOUR_DOMAIN/incoming-call` (you'll fill this in after setup)

### 2. Groq (STT + LLM)
1. Sign up at [console.groq.com](https://console.groq.com)
2. Create an API key
3. Note the key — you'll need it as `GROQ_API_KEY`

### 3. Zoho Mail
1. Sign up at [zoho.com/mail](https://www.zoho.com/mail) — choose the **Mail-Only plan**
2. Add your domain (e.g. `voicemail.yourdomain.com`) — verify via DNS TXT record
3. Go to Zoho API Console → create a **Server-Based Application**
4. Get **Client ID** and **Client Secret**
5. Run the OAuth flow once to get an **Admin Refresh Token** (see below)
6. Add DNS records:
   - SPF: `v=spf1 include:zoho.com ~all`
   - DKIM: Zoho provides the TXT record
   - DMARC: `v=DMARC1; p=none; rua=mailto:dmarc@yourdomain.com`

#### Getting the Zoho Admin Refresh Token (one-time)
```bash
# Step 1: Go to this URL in a browser (replace CLIENT_ID and DOMAIN)
https://accounts.zoho.com/oauth/v2/auth?scope=ZohoMail.accounts.CREATE,ZohoMail.messages.ALL&client_id=YOUR_CLIENT_ID&response_type=code&access_type=offline&redirect_uri=https://localhost

# Step 2: Approve → copy the "code" from the redirect URL
# Step 3: Exchange for tokens
curl -X POST "https://accounts.zoho.com/oauth/v2/token" \
  -d "code=CODE_FROM_STEP_2&client_id=YOUR_CLIENT_ID&client_secret=YOUR_CLIENT_SECRET&redirect_uri=https://localhost&grant_type=authorization_code"

# The response contains "refresh_token" — save it as ZOHO_ADMIN_REFRESH_TOKEN
```

### 4. Sentry (error monitoring)
1. Sign up at [sentry.io](https://sentry.io), create a Python project
2. Copy the DSN URL — that's `SENTRY_DSN`

### 5. AWS (optional for Phase 1 dev, required for production)
- **PostgreSQL**: Use the Docker Compose setup locally, or RDS in production
- **Redis**: Docker Compose locally, or ElastiCache in production
- **S3**: Only needed for call recording (production)
- **Textract**: Only needed for attachment OCR — ensure IAM role has `textract:DetectDocumentText`

---

## Local Development Setup

### Step 1: Clone and install

```bash
git clone <your-repo>
cd voice-email-assistant

# Create virtual environment
python -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate

pip install -r requirements.txt
```

### Step 2: Configure environment

```bash
cp .env.example .env
# Now edit .env and fill in your values (see Prerequisites above)
```

**Minimum required for local testing:**
```env
ENV=development
BASE_URL=https://YOUR-NGROK-URL.ngrok.io   # See Step 4
TWILIO_ACCOUNT_SID=ACxxx
TWILIO_AUTH_TOKEN=xxx
TWILIO_PHONE_NUMBER=+1xxxxxxxxxx
GROQ_API_KEY=gsk_xxx
ZOHO_ADMIN_CLIENT_ID=xxx
ZOHO_ADMIN_CLIENT_SECRET=xxx
ZOHO_ADMIN_REFRESH_TOKEN=xxx
ZOHO_DOMAIN=voicemail.yourdomain.com
DATABASE_URL=postgresql+asyncpg://voicemail:voicemail@localhost:5432/voicemail_db
REDIS_URL=redis://localhost:6379
FERNET_KEY=   # generate below
```

**Generate FERNET_KEY:**
```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### Step 3: Start Postgres + Redis

```bash
docker compose up postgres redis -d
```

Wait ~10 seconds, then verify:
```bash
docker compose ps
# Both should show "healthy"
```

### Step 4: Expose localhost to Twilio via ngrok

Twilio needs a public HTTPS URL to hit your webhooks. ngrok provides this for free.

```bash
# Install ngrok from https://ngrok.com/download, then:
ngrok http 8000
```

Copy the `https://xxxx.ngrok.io` URL. Put it in your `.env` as `BASE_URL`.

### Step 5: Run the app

```bash
python -m app.main
# Or:
uvicorn app.main:app --reload --port 8000
```

You should see:
```
INFO  Voice Email Assistant starting — ENV=development
INFO  Base URL: https://xxxx.ngrok.io
INFO  Application startup complete.
```

Visit `http://localhost:8000/docs` to see all endpoints.

### Step 6: Configure Twilio webhook

In Twilio Console → Phone Numbers → Your Number:
- **Voice & Fax → A Call Comes In**: Set to `https://YOUR_NGROK/incoming-call` (HTTP POST)
- **Call Status Changes**: Set to `https://YOUR_NGROK/call-status` (HTTP POST)

### Step 7: Test the call flow

1. Call your Twilio number from any phone
2. You'll hear: *"This call may be recorded... Welcome to Voice Email..."*
3. First call → registration flow
4. Say your name, set a PIN, optionally add SMS recovery
5. Get your email address announced letter by letter
6. You're in the main menu!

---

## Running Tests

```bash
pytest tests/ -v
```

Tests cover: PIN hashing, OTP extraction, TwiML building, relative time helpers.

---

## Project Structure

```
voice-email-assistant/
├── app/
│   ├── main.py                    # FastAPI app factory + lifespan
│   ├── core/
│   │   ├── config.py              # Settings (loads from .env)
│   │   ├── redis_client.py        # Session management, rate limiting
│   │   ├── logging_setup.py       # Sentry + structured logging
│   │   └── twilio_security.py     # Webhook signature validation
│   ├── models/
│   │   └── database.py            # All SQLAlchemy models + async engine
│   ├── adapters/
│   │   └── zoho_adapter.py        # IMAP/SMTP + Zoho Admin API + EmailAdapter base
│   ├── services/
│   │   ├── user_service.py        # User CRUD, PIN hash, lockout
│   │   ├── groq_service.py        # Whisper STT, LLaMA LLM, OTP regex
│   │   └── twiml_builder.py       # All TwiML response helpers
│   └── routers/
│       ├── calls.py               # /incoming-call, /recording-status, /health
│       ├── registration.py        # /register/* (new user flow)
│       ├── auth.py                # /auth/* (PIN entry, lockout, recovery)
│       └── menu.py                # /menu/* (inbox, read, reply, compose, delete)
├── tests/
│   └── test_core.py
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── .env.example
```

---

## Call Flow Diagram

```
INCOMING CALL
     │
     ▼
/incoming-call
     │ ── announcement + recording
     ▼
/auth/check
     │
     ├── phone NOT in DB ──────────────────────► /register/start
     │                                               │ name → PIN → recovery → /register/create
     │                                               │ creates Zoho mailbox + DB user
     │                                               ▼
     │                                           /menu/main ◄─────────────────────────┐
     │                                                                                  │
     ├── account LOCKED ────────────────────────► hangup (+ optional SMS OTP)          │
     │                                                                                  │
     └── registered ───────────────────────────► /auth/verify-pin                      │
                                                      │                                  │
                                               PIN correct ──────────────────────────────┘
                                                      │
                                               PIN wrong (< 5) → re-prompt
                                               PIN wrong (= 5) → lock + SMS OTP → hangup

/menu/main
     ├── 1 → /menu/inbox → /menu/read-header
     │             │ 1=read body → OTP detection → read aloud
     │             │ 2=next email
     │             │ 3=delete (confirm)
     │             │ 4=reply → record → Groq STT → confirm → SMTP send
     ├── 2 → /menu/compose-to → subject → body record → confirm → SMTP send
     ├── 3 → sent folder
     ├── 4 → settings (change PIN)
     └── * → hangup
```

---

## Zoho App Password (Required for IMAP/SMTP)

Each user's mailbox needs an **app-specific password** for IMAP/SMTP access (not the admin account password).

When you create a mailbox via the admin API, you'll need to:
1. Log into that mailbox via Zoho webmail once
2. Go to Account Settings → Security → App Passwords → Generate
3. Store that app password encrypted in your DB alongside the user record

For Phase 1 dev/testing, add `zoho_app_password` as a column to the `users` table (encrypted with Fernet), or pass it through session context.

---

## Production Deployment (ECS Fargate)

```bash
# Build and push image
docker build -t voice-email-assistant .
docker tag voice-email-assistant:latest YOUR_ECR_REPO/voice-email-assistant:latest
docker push YOUR_ECR_REPO/voice-email-assistant:latest

# ECS task definition key settings:
# - CPU: 1024 (1 vCPU)
# - Memory: 2048 MB
# - PORT: 8000
# - ALB idle timeout: 120s (calls last longer than default 60s)
# - Load env vars from AWS Secrets Manager (not .env files)
```

---

## Key Security Notes

- **Never log PINs** — the code never puts raw PIN in any log or DB field
- **bcrypt cost=12** — slow enough to resist brute force
- **Twilio signature validation** — all webhooks verified in production
- **FERNET_KEY in Secrets Manager** — never in .env or git
- **Verification codes** — only read aloud when `session.authed == True`
- **Rate limiting** — 10 calls/hour per phone number via Redis

---

## Common Issues

| Problem | Fix |
|---|---|
| `Connection refused` on DB | Run `docker compose up postgres redis -d` first |
| Twilio webhook 403 | Check `BASE_URL` matches your ngrok URL exactly |
| Zoho mailbox creation 401 | Your admin refresh token expired — re-run OAuth flow |
| Groq STT returns empty | Check `GROQ_API_KEY` is set; audio format must be wav/mp3 |
| `session expired` mid-call | Redis TTL is 30 min; increase `SESSION_TTL` in redis_client.py if needed |
| ngrok URL changed | Update `BASE_URL` in `.env` AND update Twilio webhook URL |
