"""
app/adapters/zoho_adapter.py
Zoho Mail operations:
  - Admin API: create mailbox for new user
  - IMAP: read inbox, fetch body, delete
  - SMTP: send reply / compose

EmailAdapter abstract base is here so Phase 3 adapters just implement the same interface.
"""
import asyncio
import email as email_lib
import imaplib
import logging
import re
import smtplib
import ssl
from dataclasses import dataclass, field
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

import html2text
import httpx

from app.core.config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)


# ── Data classes ──────────────────────────────────────────────────────────────
@dataclass
class EmailMeta:
    uid: str
    from_address: str
    subject: str
    received_at: datetime
    is_read: bool = False
    has_attachment: bool = False


@dataclass
class EmailMessage:
    uid: str
    from_address: str
    subject: str
    body: str                      # plain text, HTML stripped
    received_at: datetime
    has_attachment: bool = False
    attachments: list = field(default_factory=list)  # list of (filename, bytes)


# ── Base adapter interface ────────────────────────────────────────────────────
class EmailAdapter:
    async def get_inbox(self, limit: int = 10) -> list[EmailMeta]:
        raise NotImplementedError

    async def get_message(self, uid: str) -> EmailMessage:
        raise NotImplementedError

    async def send(self, to: str, subject: str, body: str, reply_to_uid: Optional[str] = None):
        raise NotImplementedError

    async def delete(self, uid: str):
        raise NotImplementedError

    async def mark_read(self, uid: str):
        raise NotImplementedError


# ── Zoho IMAP/SMTP adapter ────────────────────────────────────────────────────
class ZohoAdapter(EmailAdapter):
    """
    Uses app-specific password for IMAP/SMTP.
    Generate app password in Zoho account settings → Security → App Passwords.
    """

    def __init__(self, email_address: str, app_password: str):
        self.email_address = email_address
        self.app_password = app_password
        self._h2t = html2text.HTML2Text()
        self._h2t.ignore_links = True
        self._h2t.ignore_images = True

    def _imap_connect(self) -> imaplib.IMAP4_SSL:
        ctx = ssl.create_default_context()
        conn = imaplib.IMAP4_SSL(settings.ZOHO_IMAP_HOST, settings.ZOHO_IMAP_PORT, ssl_context=ctx)
        conn.login(self.email_address, self.app_password)
        return conn

    async def get_inbox(self, limit: int = 10) -> list[EmailMeta]:
        """Fetch inbox headers (runs synchronous IMAP in thread pool)."""
        return await asyncio.get_event_loop().run_in_executor(
            None, self._sync_get_inbox, limit
        )

    def _sync_get_inbox(self, limit: int) -> list[EmailMeta]:
        results = []
        try:
            conn = self._imap_connect()
            conn.select("INBOX")

            # Fetch all (sorted by date desc)
            _, all_data = conn.search(None, "ALL")
            all_uids = all_data[0].split() if all_data[0] else []

            _, unseen_data = conn.search(None, "UNSEEN")
            unseen_uids = set(unseen_data[0].split()) if unseen_data[0] else set()

            # Most recent first
            uids_to_fetch = list(reversed(all_uids))[:limit]

            for uid in uids_to_fetch:
                _, msg_data = conn.fetch(uid, "(RFC822.HEADER)")
                if not msg_data or not msg_data[0]:
                    continue
                raw_header = msg_data[0][1]
                msg = email_lib.message_from_bytes(raw_header)

                from_addr = email_lib.utils.parseaddr(msg.get("From", ""))[1]
                subject = msg.get("Subject", "(no subject)")
                date_str = msg.get("Date", "")
                try:
                    received_at = email_lib.utils.parsedate_to_datetime(date_str)
                except Exception:
                    received_at = datetime.utcnow()

                # Check for attachments
                _, full_data = conn.fetch(uid, "(BODYSTRUCTURE)")
                has_att = False
                if full_data and full_data[0]:
                    struct_str = str(full_data[0][1])
                    has_att = "attachment" in struct_str.lower() or "application/" in struct_str.lower()

                results.append(EmailMeta(
                    uid=uid.decode(),
                    from_address=from_addr,
                    subject=self._decode_header(subject),
                    received_at=received_at,
                    is_read=(uid not in unseen_uids),
                    has_attachment=has_att,
                ))

            conn.logout()
        except Exception as e:
            logger.error(f"IMAP get_inbox error for {self.email_address}: {e}")
            import sentry_sdk
            sentry_sdk.capture_exception(e)
        return results

    async def get_message(self, uid: str) -> Optional[EmailMessage]:
        return await asyncio.get_event_loop().run_in_executor(
            None, self._sync_get_message, uid
        )

    def _sync_get_message(self, uid: str) -> Optional[EmailMessage]:
        try:
            conn = self._imap_connect()
            conn.select("INBOX")

            _, msg_data = conn.fetch(uid.encode(), "(RFC822)")
            if not msg_data or not msg_data[0]:
                return None

            raw = msg_data[0][1]
            msg = email_lib.message_from_bytes(raw)

            from_addr = email_lib.utils.parseaddr(msg.get("From", ""))[1]
            subject = self._decode_header(msg.get("Subject", "(no subject)"))
            date_str = msg.get("Date", "")
            try:
                received_at = email_lib.utils.parsedate_to_datetime(date_str)
            except Exception:
                received_at = datetime.utcnow()

            body = ""
            attachments = []
            has_attachment = False

            if msg.is_multipart():
                for part in msg.walk():
                    content_type = part.get_content_type()
                    disposition = str(part.get("Content-Disposition", ""))

                    if "attachment" in disposition:
                        has_attachment = True
                        fname = part.get_filename() or "attachment"
                        attachments.append((fname, part.get_payload(decode=True)))
                    elif content_type == "text/plain" and not body:
                        payload = part.get_payload(decode=True)
                        if payload:
                            body = payload.decode("utf-8", errors="replace")
                    elif content_type == "text/html" and not body:
                        payload = part.get_payload(decode=True)
                        if payload:
                            body = self._h2t.handle(payload.decode("utf-8", errors="replace"))
            else:
                payload = msg.get_payload(decode=True)
                if payload:
                    ct = msg.get_content_type()
                    body = payload.decode("utf-8", errors="replace")
                    if ct == "text/html":
                        body = self._h2t.handle(body)

            # Mark as read
            conn.store(uid.encode(), "+FLAGS", "\\Seen")
            conn.logout()

            return EmailMessage(
                uid=uid,
                from_address=from_addr,
                subject=subject,
                body=body.strip(),
                received_at=received_at,
                has_attachment=has_attachment,
                attachments=attachments,
            )
        except Exception as e:
            logger.error(f"IMAP get_message error: {e}")
            import sentry_sdk
            sentry_sdk.capture_exception(e)
            return None

    async def send(self, to: str, subject: str, body: str, reply_to_uid: Optional[str] = None):
        await asyncio.get_event_loop().run_in_executor(
            None, self._sync_send, to, subject, body
        )

    def _sync_send(self, to: str, subject: str, body: str):
        try:
            msg = MIMEMultipart()
            msg["From"] = self.email_address
            msg["To"] = to
            msg["Subject"] = subject
            msg.attach(MIMEText(body, "plain"))

            with smtplib.SMTP(settings.ZOHO_SMTP_HOST, settings.ZOHO_SMTP_PORT) as server:
                server.starttls()
                server.login(self.email_address, self.app_password)
                server.send_message(msg)

            logger.info(f"Email sent from {self.email_address} to {to}, subject={subject[:50]}")
        except Exception as e:
            logger.error(f"SMTP send error: {e}")
            import sentry_sdk
            sentry_sdk.capture_exception(e)
            raise

    async def delete(self, uid: str):
        await asyncio.get_event_loop().run_in_executor(None, self._sync_delete, uid)

    def _sync_delete(self, uid: str):
        try:
            conn = self._imap_connect()
            conn.select("INBOX")
            conn.store(uid.encode(), "+FLAGS", "\\Deleted")
            conn.expunge()
            conn.logout()
        except Exception as e:
            logger.error(f"IMAP delete error: {e}")
            import sentry_sdk
            sentry_sdk.capture_exception(e)
            raise

    async def mark_read(self, uid: str):
        await asyncio.get_event_loop().run_in_executor(None, self._sync_mark_read, uid)

    def _sync_mark_read(self, uid: str):
        try:
            conn = self._imap_connect()
            conn.select("INBOX")
            conn.store(uid.encode(), "+FLAGS", "\\Seen")
            conn.logout()
        except Exception as e:
            logger.error(f"IMAP mark_read error: {e}")

    @staticmethod
    def _decode_header(raw: str) -> str:
        """Decode RFC 2047 encoded header values."""
        decoded_parts = email_lib.header.decode_header(raw)
        result = []
        for part, charset in decoded_parts:
            if isinstance(part, bytes):
                result.append(part.decode(charset or "utf-8", errors="replace"))
            else:
                result.append(part)
        return " ".join(result)


# ── Zoho Admin API — create mailbox ──────────────────────────────────────────
async def get_zoho_admin_token() -> str:
    """
    Exchange the long-lived admin refresh token for a fresh access token.
    """
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            "https://accounts.zoho.com/oauth/v2/token",
            data={
                "refresh_token": settings.ZOHO_ADMIN_REFRESH_TOKEN,
                "client_id": settings.ZOHO_ADMIN_CLIENT_ID,
                "client_secret": settings.ZOHO_ADMIN_CLIENT_SECRET,
                "grant_type": "refresh_token",
            },
        )
        resp.raise_for_status()
        return resp.json()["access_token"]


async def create_zoho_mailbox(display_name: str, account_name: str) -> dict:
    """
    Create a mailbox in Zoho.
    account_name = 'john.doe' → john.doe@ZOHO_DOMAIN
    Returns the created account details.
    """
    import secrets as _secrets

    access_token = await get_zoho_admin_token()
    headers = {"Authorization": f"Zoho-oauthtoken {access_token}"}

    payload = {
        "displayName": display_name,
        "accountName": account_name,
        "password": _secrets.token_hex(16),  # random — user never needs this
        "roleId": "1",
    }

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"https://mail.zoho.com/api/organization/{settings.ZOHO_DOMAIN}/accounts",
            headers=headers,
            json=payload,
        )

    if resp.status_code == 200:
        return resp.json()
    elif resp.status_code == 409:
        raise ValueError(f"Mailbox {account_name} already exists")
    else:
        raise RuntimeError(f"Zoho API error {resp.status_code}: {resp.text}")


# ── Adapter factory ───────────────────────────────────────────────────────────
def get_adapter(user) -> EmailAdapter:
    """
    Phase 1/2: always use ZohoAdapter.
    Phase 3: extend to check user.external_accounts and return GmailAdapter etc.
    """
    # user.zoho_app_password should be stored securely (encrypted in DB)
    # For Phase 1 we pass the app password directly
    app_password = getattr(user, "zoho_app_password", "")
    return ZohoAdapter(user.email_address, app_password)
