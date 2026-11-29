import asyncio
import base64
import email
import imaplib
import json
import logging
import os
import smtplib
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.mime.text import MIMEText
from typing import Iterator, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests
from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from google import genai
from google.genai import types
from google.oauth2 import service_account
from googleapiclient.discovery import Resource, build

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("jarvis")

LOCAL_TZ = ZoneInfo("Europe/Berlin")
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "").strip()
APP_URL = os.getenv("APP_URL", "").strip().rstrip("/")
GOOGLE_API_KEY = (os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip()

LAST_SEEN_MAIL_UID: Optional[str] = None
NOTIFIED_EVENT_IDS: set[str] = set()
CURRENT_CALL_CONTEXT: str = ""


# =====================================================================
# 1. ANRUF-AUSLOESER (NTFY PUSH + KONTEXT FUER DAS GESPRAECH)
# =====================================================================

def trigger_jarvis_call(reason: str, title: str = "J.A.R.V.I.S. ruft an...") -> bool:
    global CURRENT_CALL_CONTEXT
    clean_reason = " ".join(reason.split())[:300]
    CURRENT_CALL_CONTEXT = clean_reason

    if not NTFY_TOPIC or not APP_URL:
        logger.warning("Kann Anruf nicht senden: NTFY_TOPIC oder APP_URL fehlt.")
        return False

    call_url = f"{APP_URL}/call?reason={quote(clean_reason)}"
    safe_title = (
        title.replace("\u2013", "-")
        .replace("\u2014", "-")
        .encode("latin-1", "ignore")
        .decode("latin-1")
    )

    try:
        requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=f"{clean_reason} - Tippen zum Abheben.".encode("utf-8"),
            headers={
                "Title": safe_title,
                "Priority": "urgent",
                "Tags": "telephone_receiver",
                "Click": call_url,
                "Actions": f"view, Abheben, {call_url}",
            },
            timeout=10,
        )
        logger.info("Anruf ausgelöst: %s", clean_reason)
        return True
    except Exception as exc:
        logger.error("Fehler beim Senden des ntfy-Anrufs: %s", exc)
        return False


# =====================================================================
# 2. GMAIL & GOOGLE KALENDER SERVICES
# =====================================================================

class GmailService:
    IMAP_HOST = "imap.gmail.com"
    SMTP_HOST = "smtp.gmail.com"
    SMTP_PORT = 465

    def __init__(self) -> None:
        self.address: Optional[str] = os.getenv("GMAIL_ADDRESS", "").strip() or None
        self.password: Optional[str] = os.getenv("GMAIL_APP_PASSWORD", "").strip() or None

    @property
    def is_configured(self) -> bool:
        return bool(self.address and self.password)

    @staticmethod
    def _decode_header_value(raw_value: Optional[str]) -> str:
        if not raw_value:
            return ""
        decoded_parts: list[str] = []
        for chunk, encoding in decode_header(raw_value):
            if isinstance(chunk, bytes):
                decoded_parts.append(chunk.decode(encoding or "utf-8", errors="replace"))
            else:
                decoded_parts.append(chunk)
        return "".join(decoded_parts)

    @contextmanager
    def _imap_session(self) -> Iterator[imaplib.IMAP4_SSL]:
        client = imaplib.IMAP4_SSL(self.IMAP_HOST)
        try:
            client.login(self.address, self.password)  # type: ignore[arg-type]
            yield client
        finally:
            try:
                client.logout()
            except Exception:
                pass

    def check_newest_email_meta(self) -> Optional[tuple[str, str, str]]:
        if not self.is_configured:
            return None
        try:
            with self._imap_session() as mail:
                mail.select("INBOX", readonly=True)
                status, data = mail.uid("search", None, "ALL")
                if status != "OK" or not data or not data[0]:
                    return None
                uids = data[0].split()
                latest_uid = uids[-1].decode("ascii")
                _, msg_data = mail.uid("fetch", latest_uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])")
                if not msg_data or not isinstance(msg_data[0], tuple):
                    return None
                msg = email.message_from_bytes(msg_data[0][1])
                sender = self._decode_header_value(msg.get("From")) or "Unbekannt"
                subject = self._decode_header_value(msg.get("Subject")) or "(Kein Betreff)"
                return latest_uid, sender, subject
        except Exception as exc:
            logger.debug("IMAP-Check fehlgeschlagen: %s", exc)
            return None

    def fetch_recent_emails(self, limit: int = 5) -> str:
        if not self.is_configured:
            return "Gmail-Zugangsdaten fehlen auf dem Server."
        try:
            with self._imap_session() as mail:
                mail.select("INBOX", readonly=True)
                status, data = mail.search(None, "ALL")
                if status != "OK" or not data or not data[0]:
                    return "Keine E-Mails im Posteingang gefunden."

                mail_ids = data[0].split()[-limit:][::-1]
                entries: list[str] = []
                for msg_id in mail_ids:
                    _, msg_data = mail.fetch(msg_id, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])")
                    if not msg_data or not isinstance(msg_data[0], tuple):
                        continue
                    msg = email.message_from_bytes(msg_data[0][1])
                    sender = self._decode_header_value(msg.get("From")) or "Unbekannt"
                    subject = self._decode_header_value(msg.get("Subject")) or "(Kein Betreff)"
                    entries.append(f"Von: {sender} | Betreff: {subject}")
                return "\n".join(entries) if entries else "Keine E-Mails im Posteingang."
        except Exception as exc:
            logger.exception("Gmail-Abruf fehlgeschlagen")
            return f"Fehler beim Abrufen der E-Mails: {exc}"

    def send_email(self, recipient: str, subject: str, body: str) -> str:
        if not self.is_configured:
            return "Gmail-Zugangsdaten fehlen auf dem Server."
        message = MIMEText(body, "plain", "utf-8")
        message["Subject"] = subject
        message["From"] = self.address  # type: ignore[assignment]
        message["To"] = recipient
        try:
            with smtplib.SMTP_SSL(self.SMTP_HOST, self.SMTP_PORT, timeout=15) as server:
                server.login(self.address, self.password)  # type: ignore[arg-type]
                server.send_message(message)
            return f"E-Mail an {recipient} mit dem Betreff '{subject}' wurde gesendet."
        except Exception as exc:
            logger.exception("Gmail-Versand fehlgeschlagen")
            return f"Fehler beim Senden der E-Mail: {exc}"


class GoogleCalendarService:
    SCOPES = ["https://www.googleapis.com/auth/calendar"]

    def __init__(self) -> None:
        self.calendar_id: str = os.getenv("GOOGLE_CALENDAR_ID", "daniellessentin09@gmail.com").strip()
        self._service: Optional[Resource] = None

    def _get_client(self) -> Resource:
        if self._service is not None:
            return self._service
        raw_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
        if not raw_json:
            raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON ist nicht gesetzt.")
        credentials = service_account
