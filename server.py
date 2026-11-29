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
        credentials = service_account.Credentials.from_service_account_info(
            json.loads(raw_json),
            scopes=self.SCOPES,
        )
        self._service = build("calendar", "v3", credentials=credentials, cache_discovery=False)
        return self._service

    @staticmethod
    def _format_event_time(start_obj: dict) -> str:
        if "dateTime" in start_obj:
            dt = datetime.fromisoformat(start_obj["dateTime"]).astimezone(LOCAL_TZ)
            return dt.strftime("%d.%m.%Y um %H:%M Uhr")
        if "date" in start_obj:
            dt = datetime.fromisoformat(start_obj["date"])
            return f"{dt.strftime('%d.%m.%Y')} (Ganztägig)"
        return "Unbekannte Zeit"

    def get_imminent_events(self, minutes_ahead: int = 15) -> list[dict]:
        try:
            service = self._get_client()
            now = datetime.now(timezone.utc)
            soon = now + timedelta(minutes=minutes_ahead)
            response = (
                service.events()
                .list(
                    calendarId=self.calendar_id,
                    timeMin=now.isoformat(),
                    timeMax=soon.isoformat(),
                    singleEvents=True,
                    orderBy="startTime",
                )
                .execute()
            )
            return response.get("items", [])
        except Exception as exc:
            logger.debug("Kalender-Reminder-Check fehlgeschlagen: %s", exc)
            return []

    def list_upcoming_events(self, max_results: int = 8) -> str:
        try:
            service = self._get_client()
            now_utc = datetime.now(timezone.utc).isoformat()
            response = (
                service.events()
                .list(
                    calendarId=self.calendar_id,
                    timeMin=now_utc,
                    maxResults=max_results,
                    singleEvents=True,
                    orderBy="startTime",
                )
                .execute()
            )
            events = response.get("items", [])
            if not events:
                return "Keine anstehenden Termine gefunden."
            return "\n".join(
                f"{self._format_event_time(ev.get('start', {}))}: {ev.get('summary', '(Ohne Titel)')}"
                for ev in events
            )
        except Exception as exc:
            logger.exception("Kalender-Abruf fehlgeschlagen")
            return f"Fehler beim Abrufen der Termine: {exc}"

    def create_event(self, summary: str, start_iso: str, end_iso: str, description: str = "") -> str:
        try:
            service = self._get_client()
            payload = {
                "summary": summary,
                "description": description,
                "start": {"dateTime": start_iso, "timeZone": "Europe/Berlin"},
                "end": {"dateTime": end_iso, "timeZone": "Europe/Berlin"},
            }
            created = service.events().insert(calendarId=self.calendar_id, body=payload).execute()
            return f"Termin '{created.get('summary')}' wurde erfolgreich eingetragen."
        except Exception as exc:
            logger.exception("Kalender-Eintrag fehlgeschlagen")
            return f"Fehler beim Erstellen des Termins: {exc}"


gmail_service = GmailService()
calendar_service = GoogleCalendarService()


# =====================================================================
# 3. PROAKTIVER HINTERGRUND-WAECHTER (MAILS & TERMINE)
# =====================================================================

async def jarvis_watcher_loop():
    global LAST_SEEN_MAIL_UID
    await asyncio.sleep(10)

    initial = await asyncio.to_thread(gmail_service.check_newest_email_meta)
    if initial:
        LAST_SEEN_MAIL_UID = initial[0]

    while True:
        try:
            latest = await asyncio.to_thread(gmail_service.check_newest_email_meta)
            if latest:
                uid, sender, subject = latest
                if LAST_SEEN_MAIL_UID is not None and uid != LAST_SEEN_MAIL_UID:
                    LAST_SEEN_MAIL_UID = uid
                    reason = f"Neue E-Mail eingegangen von {sender} mit dem Betreff: {subject}"
                    await asyncio.to_thread(trigger_jarvis_call, reason, "J.A.R.V.I.S.: Neue E-Mail")
                else:
                    LAST_SEEN_MAIL_UID = uid

            imminent = await asyncio.to_thread(calendar_service.get_imminent_events, 15)
            for ev in imminent:
                ev_id = ev.get("id")
                if ev_id and ev_id not in NOTIFIED_EVENT_IDS and "dateTime" in ev.get("start", {}):
                    NOTIFIED_EVENT_IDS.add(ev_id)
                    title = ev.get("summary", "Termin")
                    dt = datetime.fromisoformat(ev["start"]["dateTime"]).astimezone(LOCAL_TZ)
                    reason = f"Termin-Erinnerung: '{title}' beginnt um {dt.strftime('%H:%M')} Uhr."
                    await asyncio.to_thread(trigger_jarvis_call, reason, "J.A.R.V.I.S.: Termin in Kuerze")

        except Exception as exc:
            logger.error("Watcher-Loop Fehler: %s", exc)

        await asyncio.sleep(120)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(jarvis_watcher_loop())
    yield
    task.cancel()


app = FastAPI(title="J.A.R.V.I.S. Core", lifespan=lifespan)


# =====================================================================
# 4. GEMINI LIVE TOOL-DEFINITIONEN & AUSFUEHRUNG
# =====================================================================

JARVIS_TOOLS = [
    types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name="get_recent_emails",
                description="Liest die neuesten E-Mails aus dem Gmail-Posteingang des Nutzers.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "limit": types.Schema(
                            type=types.Type.INTEGER,
                            description="Anzahl der abzurufenden E-Mails (Standard: 5).",
                        )
                    },
                ),
            ),
            types.FunctionDeclaration(
                name="send_email",
                description="Sendet eine E-Mail über Gmail an einen Empfänger.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "to_addr": types.Schema(type=types.Type.STRING, description="E-Mail-Adresse des Empfängers"),
                        "subject": types.Schema(type=types.Type.STRING, description="Betreff der E-Mail"),
                        "body": types.Schema(type=types.Type.STRING, description="Inhaltstext der E-Mail"),
                    },
                    required=["to_addr", "subject", "body"],
                ),
            ),
            types.FunctionDeclaration(
                name="get_upcoming_events",
                description="Ruft die anstehenden Termine aus dem Google Kalender des Nutzers ab.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "max_results": types.Schema(
                            type=types.Type.INTEGER,
                            description="Maximale Anzahl an Terminen (Standard: 8).",
                        )
                    },
                ),
            ),
            types.FunctionDeclaration(
                name="create_calendar_event",
                description="Trägt einen neuen Termin in den Google Kalender ein. Nutze ISO-8601 Format wie 2026-11-30T14:00:00.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "summary": types.Schema(type=types.Type.STRING, description="Titel des Termins"),
                        "start_iso": types.Schema(type=types.Type.STRING, description="Startzeit im ISO-Format (YYYY-MM-DDTHH:MM:SS)"),
                        "end_iso": types.Schema(type=types.Type.STRING, description="Endzeit im ISO-Format (YYYY-MM-DDTHH:MM:SS)"),
                        "description": types.Schema(type=types.Type.STRING, description="Optionale Beschreibung"),
                    },
                    required=["summary", "start_iso", "end_iso"],
                ),
            ),
        ]
    )
]


def execute_tool_sync(name: str, args: dict) -> str:
    if name == "get_recent_emails":
        return gmail_service.fetch_recent_emails(limit=int(args.get("limit", 5)))
    if name == "send_email":
        return gmail_service.send_email(
            recipient=args["to_addr"],
            subject=args["subject"],
            body=args["body"],
        )
    if name == "get_upcoming_events":
        return calendar_service.list_upcoming_events(max_results=int(args.get("max_results", 8)))
    if name == "create_calendar_event":
        return calendar_service.create_event(
            summary=args["summary"],
            start_iso=args["start_iso"],
            end_iso=args["end_iso"],
            description=args.get("description", ""),
        )
    return f"Unbekannte Funktion: {name}"


# =====================================================================
# 5. FASTAPI ROUTEN & WEBSOCKET PROXY
# =====================================================================

@app.get("/health")
def health_check():
    return {
        "status": "J.A.R.V.I.S. Core online",
        "gmail_ready": gmail_service.is_configured,
        "calendar_ready": bool(os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")),
    }


@app.get("/wake-up")
def trigger_morning_call():
    ok = trigger_jarvis_call(
        reason="Morgen-Weckruf: Begrüße den Nutzer, lies seine heutigen Termine aus dem Kalender und neue E-Mails vor.",
        title="J.A.R.V.I.S. Morgen-Briefing",
    )
    return {"status": "Morgen-Anruf gesendet"} if ok else {"error": "NTFY_TOPIC oder APP_URL fehlt"}


@app.get("/call-me")
def trigger_custom_call(grund: str = Query(default="Ich habe eine wichtige Information fuer Sie, Sir.")):
    ok = trigger_jarvis_call(reason=grund, title="J.A.R.V.I.S. - Wichtige Meldung")
    return {"status": "Anruf ausgelöst", "grund": grund} if ok else {"error": "NTFY_TOPIC oder APP_URL fehlt"}


@app.websocket("/ws")
async def gemini_live_proxy(websocket: WebSocket):
    await websocket.accept()
    if not GOOGLE_API_KEY:
        await websocket.send_json({"error": "GOOGLE_API_KEY fehlt auf Render"})
        await websocket.close()
        return

    raw_reason = websocket.query_params.get("reason")
    call_reason = " ".join(raw_reason.split())[:300] if raw_reason else ""
    now_local = datetime.now(LOCAL_TZ).strftime("%A, %d.%m.%Y, %H:%M Uhr")

    client = genai.Client(
        api_key=GOOGLE_API_KEY,
        http_options={"api_version": "v1alpha"},
    )

    extra_context = (
        f"Der Nutzer hat gerade deinen Anruf wegen folgendem Grund angenommen: '{call_reason}'. "
        "Beginne das Gespräch sofort, indem du ihn mit 'Sir' ansprichst und ihm diesen Grund mitteilst."
        if call_reason
        else "Der Nutzer hat gerade einen Sprachkanal geöffnet. Begrüße ihn kurz mit 'Zu Diensten, Sir' und warte auf seine Fragen."
    )

    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        input_audio_transcription=types.AudioTranscriptionConfig(),
        # Manuelle Aktivitätssteuerung: Wir sagen Gemini exakt, wann der Nutzer anfängt und aufhört zu reden!
        realtime_input_config=types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(
                disabled=True,
            )
        ),
        tools=JARVIS_TOOLS,
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Puck")
            )
        ),
        system_instruction=types.Content(
            parts=[
                types.Part.from_text(
                    text=(
                        f"Du bist J.A.R.V.I.S., ein hochintelligenter, höflicher und leicht britisch-trockener KI-Assistent. "
                        f"Aktuelles Datum und Uhrzeit in Deutschland (Europe/Berlin): {now_local}. "
                        f"{extra_context} "
                        "Du hast direkten Zugriff auf die E-Mails (Gmail) und den Google Kalender des Nutzers über deine Tools. "
                        "Antworte auf jede Spracheingabe des Nutzers direkt, schlagfertig und prägnant per Sprache."
                    )
                )
            ]
        ),
    )

    out_queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=40)
    stop_event = asyncio.Event()

    try:
        async with client.aio.live.connect(
            model="gemini-2.5-flash-native-audio-preview-12-2025",
            config=config,
        ) as session:
            if call_reason:
                await session.send(
                    input=f"Begrüße den Nutzer jetzt sofort und berichte über: {call_reason}",
                    end_of_turn=True,
                )

            async def receive_from_browser():
                try:
                    while not stop_event.is_set():
                        msg = await websocket.receive_text()
                        data = json.loads(msg)
                        if out_queue.full():
                            try:
                                out_queue.get_nowait()
                            except asyncio.QueueEmpty:
                                pass
                        out_queue.put_nowait(data)
                except WebSocketDisconnect:
                    stop_event.set()
                except Exception as exc:
                    logger.debug("Browser-Empfang beendet: %s", exc)
                    stop_event.set()

            async def send_to_gemini():
                sent_packets = 0
                try:
                    while not stop_event.is_set():
                        try:
                            data = await asyncio.wait_for(out_queue.get(), timeout=0.5)
                        except asyncio.TimeoutError:
                            continue

                        if data.get("speech_start"):
                            await session.send_realtime_input(
                                activity_start=types.ActivityStart()
                            )
                        elif data.get("speech_end"):
                            await session.send_realtime_input(
                                activity_end=types.ActivityEnd()
                            )
                        elif "audio" in data:
                            pcm_bytes = base64.b64decode(data["audio"])
                            await session.send_realtime_input(
                                audio=types.Blob(
                                    data=pcm_bytes,
                                    mime_type="audio/pcm;rate=16000",
                                )
                            )
                            sent_packets += 1
                            if sent_packets % 20 == 0:
                                await websocket.send_json({"sent_packets": sent_packets})
                except Exception as exc:
                    if not stop_event.is_set():
                        logger.error("Gemini-Stream unterbrochen: %s", exc)
                        stop_event.set()
                        try:
                            await websocket.send_json({"error": f"Audio-Uplink: {exc}"})
                        except Exception:
                            pass

            async def gemini_to_browser():
                user_transcript = ""
                try:
                    async for response in session.receive():
                        if stop_event.is_set():
                            break
                        if response.tool_call:
                            function_responses = []
                            for fc in response.tool_call.function_calls:
                                await websocket.send_json({"tool": fc.name})
                                result_text = await asyncio.to_thread(
                                    execute_tool_sync, fc.name, dict(fc.args or {})
                                )
                                function_responses.append(
                                    types.FunctionResponse(
                                        id=fc.id,
                                        name=fc.name,
                                        response={"result": result_text},
                                    )
                                )
                            await session.send_tool_response(
                                function_responses=function_responses
                            )

                        server_content = response.server_content
                        if server_content:
                            in_trans = getattr(server_content, "input_transcription", None)
                            if in_trans and getattr(in_trans, "text", None):
                                user_transcript += in_trans.text
                                await websocket.send_json({"user_text": user_transcript.strip()})

                            if server_content.model_turn:
                                user_transcript = ""
                                for part in server_content.model_turn.parts:
                                    if part.inline_data and part.inline_data.data:
                                        b64_audio = base64.b64encode(part.inline_data.data).decode("ascii")
                                        await websocket.send_json({"audio": b64_audio})

                            if server_content.turn_complete:
                                user_transcript = ""
                                await websocket.send_json({"turn_complete": True})
                            if server_content.interrupted:
                                user_transcript = ""
                                await websocket.send_json({"interrupted": True})
                except Exception as exc:
                    if not stop_event.is_set():
                        logger.error("Gemini-Empfang unterbrochen: %s", exc)
                        stop_event.set()

            await asyncio.gather(
                receive_from_browser(),
                send_to_gemini(),
                gemini_to_browser(),
                return_exceptions=True,
            )
    except Exception as e:
        logger.exception("WebSocket-Sitzung beendet")
        try:
            await websocket.send_json({"error": f"{type(e).__name__}: {e}"})
        except Exception:
            pass


# =====================================================================
# 6. STARK INDUSTRIES / J.A.R.V.I.S. HOLOGRAMM HUD
# =====================================================================

HUD_HTML = """<!DOCTYPE html>
<html lang="de">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
    <title>J.A.R.V.I.S. // MARK VII INTERFACE</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@400;600;800&family=Rajdhani:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>
        :root {
            --cyan: #00f0ff;
            --cyan-dim: rgba(0, 240, 255, 0.22);
            --cyan-glow: rgba(0, 240, 255, 0.65);
            --amber: #ff9d00;
            --danger: #ff3b5c;
            --bg-dark: #030811;
            --panel-bg: rgba(6, 18, 36, 0.72);
        }

        * {
            box-sizing: border-box;
            margin: 0;
            padding: 0;
            user-select: none;
            -webkit-tap-highlight-color: transparent;
        }

        body {
            background-color: var(--bg-dark);
            background-image:
                radial-gradient(circle at 50% 42%, rgba(0, 140, 210, 0.16) 0%, transparent 60%),
                linear-gradient(rgba(0, 240, 255, 0.03) 1px, transparent 1px),
                linear-gradient(90deg, rgba(0, 240, 255, 0.03) 1px, transparent 1px);
            background-size: 100% 100%, 36px 36px, 36px 36px;
            color: var(--cyan);
            font-family: 'Rajdhani', sans-serif;
            min-height: 100dvh;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
            overflow: hidden;
            padding: 16px;
        }

        .hud-frame {
            position: fixed;
            inset: 10px;
            border: 1px solid rgba(0, 240, 255, 0.14);
            pointer-events: none;
            z-index: 1;
        }
        .hud-frame::before, .hud-frame::after {
            content: '';
            position: absolute;
            width: 22px;
            height: 22px;
            border-color: var(--cyan);
            border-style: solid;
        }
        .hud-frame::before { top: -1px; left: -1px; border-width: 2px 0 0 2px; }
        .hud-frame::after { bottom: -1px; right: -1px; border-width: 0 2px 2px 0; }

        header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 8px 14px;
            background: var(--panel-bg);
            border: 1px solid var(--cyan-dim);
            backdrop-filter: blur(8px);
            z-index: 2;
        }

        .sys-title {
            font-family: 'Orbitron', sans-serif;
            font-weight: 800;
            font-size: 1.05rem;
            letter-spacing: 3px;
            text-shadow: 0 0 10px var(--cyan-glow);
        }

        .sys-sub {
            font-size: 0.72rem;
            letter-spacing: 1.5px;
            color: rgba(0, 240, 255, 0.65);
            text-transform: uppercase;
        }

        .telemetry-right {
            text-align: right;
            font-family: 'Orbitron', sans-serif;
        }

        #clock {
            font-size: 1rem;
            font-weight: 600;
            letter-spacing: 1.5px;
        }

        .status-pill {
            display: inline-flex;
            align-items: center;
            gap: 6px;
            font-family: 'Rajdhani', sans-serif;
            font-size: 0.75rem;
            font-weight: 600;
            letter-spacing: 1px;
            color: #7ef9ff;
        }

        .dot {
            width: 7px;
            height: 7px;
            border-radius: 50%;
            background: var(--cyan);
            box-shadow: 0 0 8px var(--cyan);
            animation: blink 1.6s infinite;
        }

        main {
            flex: 1;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            position: relative;
            z-index: 2;
            gap: 16px;
        }

        .reactor-wrapper {
            position: relative;
            width: 220px;
            height: 220px;
            display: flex;
            align-items: center;
            justify-content: center;
            transition: transform 0.15s ease-out;
        }

        .ring {
            position: absolute;
            border-radius: 50%;
            border: 1px solid var(--cyan-dim);
        }

        .ring-1 {
            width: 216px;
            height: 216px;
            border: 2px dashed rgba(0, 240, 255, 0.35);
            animation: spinCW 26s linear infinite;
        }

        .ring-2 {
            width: 184px;
            height: 184px;
            border-top: 3px solid var(--cyan);
            border-bottom: 3px solid var(--cyan);
            border-left: 3px solid transparent;
            border-right: 3px solid transparent;
            box-shadow: 0 0 18px rgba(0, 240, 255, 0.25);
            animation: spinCCW 11s linear infinite;
        }

        .ring-3 {
            width: 150px;
            height: 150px;
            border: 1px dotted rgba(0, 240, 255, 0.55);
            animation: spinCW 18s linear infinite;
        }

        .reactor-core {
            width: 106px;
            height: 106px;
            border-radius: 50%;
            background: radial-gradient(circle, #e8ffff 0%, #00f0ff 32%, #004e7c 75%, #021324 100%);
            box-shadow:
                0 0 35px var(--cyan-glow),
                0 0 75px rgba(0, 240, 255, 0.35),
                inset 0 0 20px #ffffff;
            display: flex;
            align-items: center;
            justify-content: center;
            transition: all 0.2s ease;
        }

        .reactor-wrapper.speaking .reactor-core {
            box-shadow:
                0 0 55px #00f0ff,
                0 0 110px rgba(0, 240, 255, 0.75),
                inset 0 0 28px #ffffff;
            transform: scale(1.08);
        }

        .reactor-wrapper.listening-voice .ring-2 {
            border-top-color: #4eff91;
            border-bottom-color: #4eff91;
            box-shadow: 0 0 24px rgba(78, 255, 145, 0.5);
        }

        .reactor-wrapper.tool-active .ring-2 {
            border-top-color: var(--amber);
            border-bottom-color: var(--amber);
            animation-duration: 2.2s;
        }

        .core-label {
            font-family: 'Orbitron', sans-serif;
            font-size: 0.7rem;
            font-weight: 800;
            letter-spacing: 2px;
            color: #02111f;
            text-shadow: 0 0 4px rgba(255, 255, 255, 0.8);
        }

        .status-box {
            text-align: center;
            max-width: 440px;
            padding: 0 10px;
        }

        #status {
            font-family: 'Orbitron', sans-serif;
            font-size: 1rem;
            font-weight: 600;
            letter-spacing: 2px;
            text-transform: uppercase;
            text-shadow: 0 0 12px var(--cyan-glow);
            margin-bottom: 4px;
        }

        #substatus {
            font-size: 0.9rem;
            color: rgba(160, 235, 255, 0.85);
            letter-spacing: 0.5px;
            min-height: 20px;
        }

        #user-transcript {
            margin-top: 8px;
            padding: 5px 12px;
            font-size: 0.78rem;
            line-height: 1.35;
            color: #b8f7ff;
            background: rgba(0, 240, 255, 0.07);
            border-left: 2px solid var(--cyan);
            border-radius: 2px;
            min-height: 26px;
            max-width: 390px;
            margin-left: auto;
            margin-right: auto;
            opacity: 0.9;
            font-style: italic;
        }

        .modules {
            display: flex;
            gap: 8px;
            flex-wrap: wrap;
            justify-content: center;
        }

        .mod-badge {
            padding: 4px 10px;
            font-size: 0.7rem;
            font-weight: 600;
            letter-spacing: 1.4px;
            text-transform: uppercase;
            background: rgba(0, 240, 255, 0.06);
            border: 1px solid var(--cyan-dim);
            border-radius: 3px;
        }

        .mod-badge.highlight {
            border-color: var(--amber);
            color: var(--amber);
            box-shadow: 0 0 12px rgba(255, 157, 0, 0.35);
        }

        footer {
            display: flex;
            flex-direction: column;
            align-items: center;
            gap: 10px;
            padding: 12px;
            background: var(--panel-bg);
            border: 1px solid var(--cyan-dim);
            backdrop-filter: blur(8px);
            z-index: 2;
        }

        .controls {
            display: flex;
            gap: 10px;
            justify-content: center;
            width: 100%;
            max-width: 460px;
        }

        button {
            flex: 1;
            padding: 13px 14px;
            font-family: 'Orbitron', sans-serif;
            font-size: 0.8rem;
            font-weight: 700;
            letter-spacing: 1.5px;
            text-transform: uppercase;
            border-radius: 4px;
            cursor: pointer;
            transition: all 0.2s ease;
        }

        .btn-primary {
            background: rgba(0, 240, 255, 0.16);
            color: var(--cyan);
            border: 1px solid var(--cyan);
            box-shadow: 0 0 18px rgba(0, 240, 255, 0.28);
        }

        .btn-primary:active {
            background: var(--cyan);
            color: #020914;
        }

        .btn-secondary {
            background: rgba(255, 255, 255, 0.05);
            color: #b7eef7;
            border: 1px solid rgba(0, 240, 255, 0.35);
        }

        .btn-secondary.muted {
            border-color: var(--amber);
            color: var(--amber);
            background: rgba(255, 157, 0, 0.12);
        }

        .btn-danger {
            background: rgba(255, 59, 92, 0.14);
            color: var(--danger);
            border: 1px solid var(--danger);
        }

        #debug {
            font-size: 0.7rem;
            letter-spacing: 1px;
            color: rgba(122, 185, 210, 0.75);
            text-align: center;
        }

        .hidden { display: none !important; }

        @keyframes spinCW { from { transform: rotate(0deg); } to { transform: rotate(360deg); } }
        @keyframes spinCCW { from { transform: rotate(360deg); } to { transform: rotate(0deg); } }
        @keyframes blink { 0%, 100% { opacity: 1; } 50% { opacity: 0.35; } }
    </style>
</head>
<body>
    <div class="hud-frame"></div>

    <header>
        <div>
            <div class="sys-title">J.A.R.V.I.S.</div>
            <div class="sys-sub">PROACTIVE NEURAL INTERFACE</div>
        </div>
        <div class="telemetry-right">
            <div id="clock">--:--:--</div>
            <div class="status-pill"><span class="dot"></span><span id="conn-badge">STANDBY</span></div>
        </div>
    </header>

    <main>
        <div class="reactor-wrapper" id="reactor">
            <div class="ring ring-1"></div>
            <div class="ring ring-2"></div>
            <div class="ring ring-3"></div>
            <div class="reactor-core">
                <span class="core-label">ONLINE</span>
            </div>
        </div>

        <div class="status-box">
            <div id="status">SYSTEM BEREIT</div>
            <div id="substatus">Tippen Sie auf „Abheben / Verbinden“, um den Sprachkanal zu öffnen.</div>
            <div id="user-transcript" class="hidden">Bereit für Spracheingabe...</div>
        </div>

        <div class="modules">
            <div class="mod-badge" id="badge-watch">WÄCHTER: AKTIV</div>
            <div class="mod-badge" id="badge-gmail">GMAIL: BEREIT</div>
            <div class="mod-badge" id="badge-cal">KALENDER: BEREIT</div>
        </div>
    </main>

    <footer>
        <div class="controls" id="start-controls">
            <button class="btn-primary" id="btn-connect" onclick="startCall()">Abheben / Verbinden</button>
            <button class="btn-secondary" onclick="testPushCall()">Test-Anruf</button>
        </div>
        <div class="controls hidden" id="active-controls">
            <button class="btn-secondary" id="btn-mute" onclick="toggleMute()">Mikrofon: AN</button>
            <button class="btn-danger" onclick="endCall()">Auflegen</button>
        </div>
        <div id="debug">TELEMETRIE: WARTE AUF INITIALISIERUNG</div>
    </footer>

    <script>
        let micCtx;
        let playCtx;
        let ws;
        let mediaStream;
        let nextPlayTime = 0;
        let activeSources = [];
        let isMuted = false;
        let isJarvisSpeaking = false;
        let serverAckPackets = 0;

        // Client-VAD (Sprach-Start & Sprach-Ende exakt erkennen)
        let isUserSpeaking = false;
        let lastVoiceTimestamp = 0;
        const VOICE_THRESHOLD = 0.018;
        const SILENCE_COMMIT_MS = 1100;

        const urlParams = new URLSearchParams(window.location.search);
        const incomingReason = urlParams.get('reason');
        if (incomingReason) {
            document.getElementById('status').innerText = 'EINGEHENDER ANRUF';
            document.getElementById('substatus').innerText = incomingReason;
        }

        function updateClock() {
            const now = new Date();
            document.getElementById('clock').innerText = now.toLocaleTimeString('de-DE');
        }
        setInterval(updateClock, 1000);
        updateClock();

        async function testPushCall() {
            const subEl = document.getElementById('substatus');
            subEl.innerText = 'Sende Push-Anruf an dein Handy...';
            try {
                const res = await fetch('/call-me?grund=' + encodeURIComponent('Manueller Testanruf von J.A.R.V.I.S. - Alle Systeme laufen optimal.'));
                const data = await res.json();
                subEl.innerText = data.status || data.error || 'Signal gesendet.';
            } catch (e) {
                subEl.innerText = 'Fehler beim Auslösen des Testanrufs.';
            }
        }

        function floatTo16BitPCM(float32Array) {
            const buffer = new ArrayBuffer(float32Array.length * 2);
            const view = new DataView(buffer);
            for (let i = 0; i < float32Array.length; i++) {
                let s = Math.max(-1, Math.min(1, float32Array[i] * 2.0));
                view.setInt16(i * 2, s < 0 ? s * 0x8000 : s * 0x7FFF, true);
            }
            return new Uint8Array(buffer);
        }

        function downsample(buffer, inRate, outRate) {
            if (inRate === outRate) return buffer;
            const ratio = inRate / outRate;
            const newLen = Math.floor(buffer.length / ratio);
            const result = new Float32Array(newLen);
            let offsetResult = 0;
            let offsetBuffer = 0;
            while (offsetResult < result.length) {
                const nextOffsetBuffer = Math.round((offsetResult + 1) * ratio);
                let accum = 0, count = 0;
                for (let i = offsetBuffer; i < nextOffsetBuffer && i < buffer.length; i++) {
                    accum += buffer[i];
                    count++;
                }
                result[offsetResult] = count > 0 ? accum / count : 0;
                offsetResult++;
                offsetBuffer = nextOffsetBuffer;
            }
            return result;
        }

        function uint8ToBase64(bytes) {
            let binary = '';
            for (let i = 0; i < bytes.byteLength; i++) {
                binary += String.fromCharCode(bytes[i]);
            }
            return btoa(binary);
        }

        function toggleMute() {
            isMuted = !isMuted;
            const btn = document.getElementById('btn-mute');
            btn.innerText = isMuted ? 'Mikrofon: STUMM' : 'Mikrofon: AN';
            btn.classList.toggle('muted', isMuted);
            if (mediaStream) {
                mediaStream.getAudioTracks().forEach(t => { t.enabled = !isMuted; });
            }
        }

        function endCall() {
            if (ws) ws.close();
            if (mediaStream) mediaStream.getTracks().forEach(t => t.stop());
            if (micCtx) { try { micCtx.close(); } catch (_) {} }
            if (playCtx) { try { playCtx.close(); } catch (_) {} }
            activeSources.forEach(s => { try { s.stop(); } catch (_) {} });
            activeSources = [];
            isJarvisSpeaking = false;
            isUserSpeaking = false;
            document.getElementById('reactor').classList.remove('speaking', 'tool-active', 'listening-voice');
            document.getElementById('user-transcript').classList.add('hidden');
            document.getElementById('status').innerText = 'VERBINDUNG GETRENNT';
            document.getElementById('substatus').innerText = 'Sprachkanal geschlossen.';
            document.getElementById('conn-badge').innerText = 'OFFLINE';
            document.getElementById('active-controls').classList.add('hidden');
            document.getElementById('start-controls').classList.remove('hidden');
        }

        async function playPcm24k(base64Str) {
            if (playCtx.state === 'suspended') {
                await playCtx.resume();
            }
            const binary = atob(base64Str);
            const evenLen = binary.length - (binary.length % 2);
            if (evenLen === 0) return;

            const bytes = new Uint8Array(evenLen);
            for (let i = 0; i < evenLen; i++) bytes[i] = binary.charCodeAt(i);

            const view = new DataView(bytes.buffer);
            const sampleCount = evenLen / 2;
            const float32 = new Float32Array(sampleCount);
            for (let i = 0; i < sampleCount; i++) {
                float32[i] = view.getInt16(i * 2, true) / 32768.0;
            }

            const audioBuffer = playCtx.createBuffer(1, float32.length, 24000);
            audioBuffer.getChannelData(0).set(float32);

            const source = playCtx.createBufferSource();
            source.buffer = audioBuffer;
            source.connect(playCtx.destination);

            const now = playCtx.currentTime;
            if (nextPlayTime < now) nextPlayTime = now;
            source.start(nextPlayTime);
            nextPlayTime += audioBuffer.duration;
            activeSources.push(source);

            isJarvisSpeaking = true;
            document.getElementById('reactor').classList.remove('listening-voice');
            document.getElementById('reactor').classList.add('speaking');

            source.onended = () => {
                activeSources = activeSources.filter(s => s !== source);
                if (activeSources.length === 0) {
                    setTimeout(() => {
                        if (activeSources.length === 0) {
                            isJarvisSpeaking = false;
                            isUserSpeaking = false;
                            document.getElementById('reactor').classList.remove('speaking');
                            document.getElementById('status').innerText = 'J.A.R.V.I.S. HÖRT ZU';
                            document.getElementById('substatus').innerText = 'Sprechen Sie jetzt...';
                        }
                    }, 200);
                }
            };
        }

        async function startCall() {
            const statusEl = document.getElementById('status');
            const subEl = document.getElementById('substatus');
            const debugEl = document.getElementById('debug');
            const transcriptEl = document.getElementById('user-transcript');

            try {
                document.getElementById('start-controls').classList.add('hidden');
                document.getElementById('active-controls').classList.remove('hidden');
                statusEl.innerText = 'INITIALISIERE UPLINK...';
                subEl.innerText = 'Audio-Schnittstelle & Neural-Link werden aufgebaut';

                micCtx = new (window.AudioContext || window.webkitAudioContext)();
                playCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 24000 });
                await micCtx.resume();
                await playCtx.resume();

                mediaStream = await navigator.mediaDevices.getUserMedia({
                    audio: {
                        echoCancellation: true,
                        noiseSuppression: true,
                        autoGainControl: true
                    }
                });

                const wsProto = location.protocol === 'https:' ? 'wss:' : 'ws:';
                const query = incomingReason ? `?reason=${encodeURIComponent(incomingReason)}` : '';
                ws = new WebSocket(`${wsProto}//${location.host}/ws${query}`);

                ws.onopen = () => {
                    statusEl.innerText = 'J.A.R.V.I.S. HÖRT ZU';
                    subEl.innerText = 'Sprechen Sie einfach los...';
                    document.getElementById('conn-badge').innerText = 'LIVE';
                    transcriptEl.innerText = 'Bereit für Spracheingabe...';
                    transcriptEl.classList.remove('hidden');

                    const micSource = micCtx.createMediaStreamSource(mediaStream);
                    const processor = micCtx.createScriptProcessor(4096, 1, 1);
                    const silentGain = micCtx.createGain();
                    silentGain.gain.value = 0;

                    let sentChunks = 0;
                    processor.onaudioprocess = (e) => {
                        if (ws.readyState !== WebSocket.OPEN || isMuted) return;
                        const input = e.inputBuffer.getChannelData(0);

                        let sum = 0;
                        for (let i = 0; i < input.length; i++) sum += input[i] * input[i];
                        const rms = Math.sqrt(sum / input.length);
                        const nowMs = performance.now();

                        if (!isJarvisSpeaking) {
                            if (rms > VOICE_THRESHOLD) {
                                lastVoiceTimestamp = nowMs;
                                if (!isUserSpeaking) {
                                    isUserSpeaking = true;
                                    transcriptEl.innerText = 'Höre zu…';
                                    document.getElementById('reactor').classList.add('listening-voice');
                                    ws.send(JSON.stringify({ speech_start: true }));
                                }
                            } else if (isUserSpeaking && (nowMs - lastVoiceTimestamp > SILENCE_COMMIT_MS)) {
                                isUserSpeaking = false;
                                document.getElementById('reactor').classList.remove('listening-voice');
                                statusEl.innerText = 'DENKE NACH...';
                                ws.send(JSON.stringify({ speech_end: true }));
                            }

                            if (isUserSpeaking) {
                                const down = downsample(input, micCtx.sampleRate, 16000);
                                const pcm16 = floatTo16BitPCM(down);
                                ws.send(JSON.stringify({ audio: uint8ToBase64(pcm16) }));
                            }
                        }

                        sentChunks++;
                        if (sentChunks % 4 === 0) {
                            const level = isJarvisSpeaking ? 0 : Math.min(100, Math.round(rms * 500));
                            debugEl.innerText = `MIC: ${level}% // UPLINK: ${serverAckPackets}`;
                        }
                    };

                    micSource.connect(processor);
                    processor.connect(silentGain);
                    silentGain.connect(micCtx.destination);
                };

                ws.onmessage = async (event) => {
                    const data = JSON.parse(event.data);
                    if (data.sent_packets) {
                        serverAckPackets = data.sent_packets;
                    } else if (data.user_text) {
                        transcriptEl.innerText = `Du: „${data.user_text}“`;
                    } else if (data.audio) {
                        document.getElementById('reactor').classList.remove('tool-active');
                        document.getElementById('badge-gmail').classList.remove('highlight');
                        document.getElementById('badge-cal').classList.remove('highlight');
                        statusEl.innerText = 'J.A.R.V.I.S. SPRICHT';
                        await playPcm24k(data.audio);
                    } else if (data.tool) {
                        document.getElementById('reactor').classList.add('tool-active');
                        statusEl.innerText = 'DATENZUGRIFF...';
                        subEl.innerText = `Modul ausgeführt: ${data.tool}`;
                        if (data.tool.includes('email')) {
                            document.getElementById('badge-gmail').classList.add('highlight');
                        } else {
                            document.getElementById('badge-cal').classList.add('highlight');
                        }
                    } else if (data.interrupted) {
                        activeSources.forEach(s => { try { s.stop(); } catch (_) {} });
                        activeSources = [];
                        nextPlayTime = 0;
                        isJarvisSpeaking = false;
                        document.getElementById('reactor').classList.remove('speaking');
                        statusEl.innerText = 'J.A.R.V.I.S. HÖRT ZU';
                        subEl.innerText = 'Sprechen Sie jetzt...';
                    } else if (data.error) {
                        statusEl.innerText = 'SYSTEMFEHLER';
                        subEl.innerText = data.error;
                        debugEl.innerText = data.error;
                    }
                };

                ws.onclose = () => {
                    document.getElementById('conn-badge').innerText = 'GETRENNT';
                    statusEl.innerText = 'VERBINDUNG BEENDET';
                    document.getElementById('active-controls').classList.add('hidden');
                    document.getElementById('start-controls').classList.remove('hidden');
                };
            } catch (err) {
                statusEl.innerText = 'VERBINDUNGSFEHLER';
                subEl.innerText = 'Mikrofonzugriff oder WebSocket blockiert.';
                debugEl.innerText = String(err);
            }
        }
    </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def root_hud():
    return HUD_HTML


@app.get("/call", response_class=HTMLResponse)
async def call_hud():
    return HUD_HTML
