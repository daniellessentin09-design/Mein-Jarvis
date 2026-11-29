import os
import json
import imaplib
import smtplib
import email
from email.header import decode_header
from email.mime.text import MIMEText
from datetime import datetime, timezone

from google.oauth2 import service_account
from googleapiclient.discovery import build

# --- GMAIL (IMAP & SMTP über App-Passwort - läuft nie ab) ---

def _decode_str(s):
    if not s:
        return ""
    parts = decode_header(s)
    out = []
    for text, enc in parts:
        if isinstance(text, bytes):
            out.append(text.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(text)
    return "".join(out)

def get_recent_emails(limit=5):
    user = os.environ.get("GMAIL_ADDRESS")
    pw = os.environ.get("GMAIL_APP_PASSWORD")
    if not user or not pw:
        return "Gmail-Zugangsdaten fehlen auf dem Server."

    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com")
        mail.login(user, pw)
        mail.select("inbox")
        _, data = mail.search(None, "ALL")
        mail_ids = data[0].split()
        latest_ids = mail_ids[-limit:][::-1]

        results = []
        for m_id in latest_ids:
            _, msg_data = mail.fetch(m_id, "(RFC822)")
            msg = email.message_from_bytes(msg_data[0][1])
            subject = _decode_str(msg.get("Subject"))
            sender = _decode_str(msg.get("From"))
            results.append(f"Von: {sender} | Betreff: {subject}")

        mail.logout()
        return "\n".join(results) if results else "Keine E-Mails im Posteingang."
    except Exception as e:
        return f"Fehler beim Abrufen der E-Mails: {e}"

def send_email(to_addr, subject, body):
    user = os.environ.get("GMAIL_ADDRESS")
    pw = os.environ.get("GMAIL_APP_PASSWORD")
    if not user or not pw:
        return "Gmail-Zugangsdaten fehlen auf dem Server."

    try:
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = user
        msg["To"] = to_addr

        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(user, pw)
            server.send_message(msg)
        return f"E-Mail an {to_addr} mit Betreff '{subject}' wurde gesendet."
    except Exception as e:
        return f"Fehler beim Senden der E-Mail: {e}"


# --- GOOGLE KALENDER (Service Account - läuft nie ab) ---

def _get_calendar_service():
    sa_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not sa_json:
        return None
    info = json.loads(sa_json)
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/calendar"]
    )
    return build("calendar", "v3", credentials=creds)

def get_upcoming_events(max_results=10):
    cal_id = os.environ.get("GOOGLE_CALENDAR_ID", "daniellessentin09@gmail.com")
    try:
        service = _get_calendar_service()
        if not service:
            return "Kalender-Zugangsdaten fehlen auf dem Server."
        now = datetime.now(timezone.utc).isoformat()
        events_result = (
            service.events()
            .list(
                calendarId=cal_id,
                timeMin=now,
                maxResults=max_results,
                singleEvents=True,
                orderBy="startTime",
            )
            .execute()
        )
        events = events_result.get("items", [])
        if not events:
            return "Keine anstehenden Termine gefunden."
        lines = []
        for ev in events:
            start = ev["start"].get("dateTime", ev["start"].get("date"))
            lines.append(f"{start}: {ev.get('summary', '(Ohne Titel)')}")
        return "\n".join(lines)
    except Exception as e:
        return f"Fehler beim Abrufen der Termine: {e}"

def create_calendar_event(summary, start_iso, end_iso, description=""):
    cal_id = os.environ.get("GOOGLE_CALENDAR_ID", "daniellessentin09@gmail.com")
    try:
        service = _get_calendar_service()
        if not service:
            return "Kalender-Zugangsdaten fehlen auf dem Server."
        event = {
            "summary": summary,
            "description": description,
            "start": {"dateTime": start_iso, "timeZone": "Europe/Berlin"},
            "end": {"dateTime": end_iso, "timeZone": "Europe/Berlin"},
        }
        created = service.events().insert(calendarId=cal_id, body=event).execute()
        return f"Termin '{created.get('summary')}' wurde eingetragen."
    except Exception as e:
        return f"Fehler beim Erstellen des Termins: {e}"
