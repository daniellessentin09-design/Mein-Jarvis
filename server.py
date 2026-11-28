import asyncio
import base64
from collections import deque
from datetime import datetime, timezone
from email.message import EmailMessage
import json
import os
import requests
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from google import genai
from google.genai import types
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

app = FastAPI()

NTFY_TOPIC = os.getenv("NTFY_TOPIC", "").strip()
APP_URL = os.getenv("APP_URL", "").strip().rstrip("/")
GOOGLE_API_KEY = (os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip()

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
GOOGLE_REFRESH_TOKEN = os.getenv("GOOGLE_REFRESH_TOKEN", "").strip()

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/calendar",
]

# Speicher für eingehende WhatsApp-Nachrichten (über MacroDroid Webhook)
whatsapp_inbox = deque(maxlen=25)


def get_google_creds():
    if not (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET and GOOGLE_REFRESH_TOKEN):
        return None
    return Credentials(
        token=None,
        refresh_token=GOOGLE_REFRESH_TOKEN,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=GOOGLE_CLIENT_ID,
        client_secret=GOOGLE_CLIENT_SECRET,
        scopes=SCOPES,
    )


# --- GMAIL FUNKTIONEN ---
def fetch_unread_emails(limit: int = 5) -> str:
    creds = get_google_creds()
    if not creds:
        return "Google OAuth Credentials fehlen auf Render."
    try:
        service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        res = service.users().messages().list(userId="me", labelIds=["UNREAD"], maxResults=limit).execute()
        messages = res.get("messages", [])
        if not messages:
            return "Es liegen keine ungelesenen E-Mails im Posteingang vor."

        output = []
        for m in messages:
            msg = service.users().messages().get(
                userId="me", id=m["id"], format="metadata", metadataHeaders=["From", "Subject"]
            ).execute()
            headers = {h["name"]: h["value"] for h in msg.get("payload", {}).get("headers", [])}
            sender = headers.get("From", "Unbekannt")
            subject = headers.get("Subject", "(Kein Betreff)")
            snippet = msg.get("snippet", "")[:180]
            output.append(f"Von: {sender} | Betreff: {subject} | Vorschau: {snippet}")
        return "\n".join(output)
    except Exception as e:
        return f"Fehler beim Abrufen der Gmail-Nachrichten: {e}"


def send_gmail_message(to: str, subject: str, body: str) -> str:
    creds = get_google_creds()
    if not creds:
        return "Google OAuth Credentials fehlen auf Render."
    try:
        service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        message = EmailMessage()
        message.set_content(body)
        message["To"] = to
        message["Subject"] = subject
        encoded = base64.urlsafe_b64encode(message.as_bytes()).decode("utf-8")
        service.users().messages().send(userId="me", body={"raw": encoded}).execute()
        return f"E-Mail an {to} mit Betreff '{subject}' wurde erfolgreich gesendet."
    except Exception as e:
        return f"Fehler beim Senden der E-Mail: {e}"


# --- KALENDER FUNKTIONEN ---
def fetch_upcoming_events(limit: int = 7) -> str:
    creds = get_google_creds()
    if not creds:
        return "Google OAuth Credentials fehlen auf Render."
    try:
        service = build("calendar", "v3", credentials=creds, cache_discovery=False)
        now = datetime.now(timezone.utc).isoformat()
        events_result = (
            service.events()
            .list(
                calendarId="primary",
                timeMin=now,
                maxResults=limit,
                singleEvents=True,
                orderBy="startTime",
            )
            .execute()
        )
        events = events_result.get("items", [])
        if not events:
            return "Es stehen aktuell keine kommenden Termine im Kalender."

        lines = []
        for ev in events:
            start = ev["start"].get("dateTime", ev["start"].get("date"))
            summary = ev.get("summary", "(Ohne Titel)")
            lines.append(f"{start}: {summary}")
        return "\n".join(lines)
    except Exception as e:
        return f"Fehler beim Abrufen der Kalendertermine: {e}"


def add_calendar_event(summary: str, start_iso: str, end_iso: str, description: str = "") -> str:
    creds = get_google_creds()
    if not creds:
        return "Google OAuth Credentials fehlen auf Render."
    try:
        service = build("calendar", "v3", credentials=creds, cache_discovery=False)
        event = {
            "summary": summary,
            "description": description,
            "start": {"dateTime": start_iso, "timeZone": "Europe/Berlin"},
            "end": {"dateTime": end_iso, "timeZone": "Europe/Berlin"},
        }
        created = service.events().insert(calendarId="primary", body=event).execute()
        return f"Termin '{created.get('summary')}' wurde für {start_iso} im Kalender eingetragen."
    except Exception as e:
        return f"Fehler beim Erstellen des Termins: {e}"


# --- WHATSAPP BRIDGE FUNKTIONEN ---
def get_whatsapp_messages(limit: int = 5) -> str:
    if not whatsapp_inbox:
        return "Es liegen aktuell keine neuen WhatsApp-Nachrichten vor."
    items = list(whatsapp_inbox)[-limit:]
    return "\n".join(
        f"[{m['time']}] {m['sender']}: {m['text']}" for m in reversed(items)
    )


def send_whatsapp_via_phone(recipient: str, text: str) -> str:
    if not NTFY_TOPIC:
        return "NTFY_TOPIC fehlt auf Render, WhatsApp-Befehl konnte nicht ans Handy gesendet werden."
    try:
        payload = json.dumps({"action": "send_whatsapp", "to": recipient, "text": text})
        requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}-cmd",
            data=payload.encode("utf-8"),
            headers={"Title": f"WhatsApp an {recipient}", "Tags": "speech_balloon"},
            timeout=5,
        )
        return f"WhatsApp-Nachricht an {recipient} ('{text}') wurde zum Senden an dein Handy übermittelt."
    except Exception as e:
        return f"Fehler beim Übermitteln der WhatsApp-Nachricht: {e}"


JARVIS_TOOLS = [
    types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name="end_call",
                description="Beendet das laufende Telefongespräch und legt auf, nachdem du dich kurz verabschiedet hast.",
                parameters=types.Schema(type=types.Type.OBJECT, properties={}),
            ),
            types.FunctionDeclaration(
                name="get_unread_emails",
                description="Liest ungelesene E-Mails aus Gmail vor.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "limit": types.Schema(type=types.Type.INTEGER, description="Anzahl Mails (Standard 5)"),
                    },
                ),
            ),
            types.FunctionDeclaration(
                name="send_email",
                description="Sendet eine E-Mail über Gmail.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "to": types.Schema(type=types.Type.STRING, description="Empfänger E-Mail-Adresse"),
                        "subject": types.Schema(type=types.Type.STRING, description="Betreff"),
                        "body": types.Schema(type=types.Type.STRING, description="Nachrichtentext"),
                    },
                    required=["to", "subject", "body"],
                ),
            ),
            types.FunctionDeclaration(
                name="get_upcoming_events",
                description="Liest anstehende Termine aus dem Google Kalender des Nutzers vor.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "limit": types.Schema(type=types.Type.INTEGER, description="Anzahl Termine (Standard 7)"),
                    },
                ),
            ),
            types.FunctionDeclaration(
                name="create_calendar_event",
                description="Trägt einen neuen Termin in den Google Kalender ein. Nutze ISO-8601 Format wie 2026-11-30T15:00:00.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "summary": types.Schema(type=types.Type.STRING, description="Titel des Termins"),
                        "start_iso": types.Schema(type=types.Type.STRING, description="Startzeit z.B. 2026-11-30T14:00:00"),
                        "end_iso": types.Schema(type=types.Type.STRING, description="Endzeit z.B. 2026-11-30T15:00:00"),
                        "description": types.Schema(type=types.Type.STRING, description="Optionale Beschreibung"),
                    },
                    required=["summary", "start_iso", "end_iso"],
                ),
            ),
            types.FunctionDeclaration(
                name="get_whatsapp_messages",
                description="Liest eingegangene WhatsApp-Nachrichten vor.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "limit": types.Schema(type=types.Type.INTEGER, description="Anzahl Nachrichten (Standard 5)"),
                    },
                ),
            ),
            types.FunctionDeclaration(
                name="send_whatsapp_message",
                description="Sendet eine WhatsApp-Nachricht über das Android-Handy des Nutzers.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "recipient": types.Schema(type=types.Type.STRING, description="Name oder Nummer des Empfängers"),
                        "text": types.Schema(type=types.Type.STRING, description="Nachrichtentext"),
                    },
                    required=["recipient", "text"],
                ),
            ),
        ]
    )
]


@app.get("/")
def health_check():
    return {"status": "J.A.R.V.I.S. Server online (Live Audio + Gmail + Calendar + WhatsApp)"}


@app.post("/webhook/whatsapp")
async def receive_whatsapp_webhook(request: Request):
    """Empfängt eingehende WhatsApp-Benachrichtigungen von MacroDroid/Tasker."""
    try:
        data = await request.json()
    except Exception:
        form = await request.form()
        data = dict(form)
    sender = str(data.get("sender") or data.get("title") or "Unbekannt").strip()
    text = str(data.get("text") or data.get("message") or "").strip()
    if text:
        whatsapp_inbox.append(
            {
                "sender": sender,
                "text": text,
                "time": datetime.now().strftime("%H:%M"),
            }
        )
    return {"status": "ok", "count": len(whatsapp_inbox)}


@app.get("/wake-up")
def trigger_morning_call():
    if not NTFY_TOPIC or not APP_URL:
        return {"error": "NTFY_TOPIC oder APP_URL fehlt in den Environment Variables"}

    requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data="Eingehender Anruf von J.A.R.V.I.S. – Tippen zum Abheben.".encode("utf-8"),
        headers={
            "Title": "J.A.R.V.I.S. ruft an...",
            "Priority": "urgent",
            "Tags": "telephone_receiver",
            "Click": f"{APP_URL}/call",
            "Actions": f"view, Abheben, {APP_URL}/call",
        },
    )
    return {"status": "Anruf-Signal an Handy gesendet"}


@app.websocket("/ws")
async def gemini_live_proxy(websocket: WebSocket):
    await websocket.accept()
    if not GOOGLE_API_KEY:
        await websocket.send_json({"error": "GOOGLE_API_KEY fehlt auf Render"})
        await websocket.close()
        return

    client = genai.Client(
        api_key=GOOGLE_API_KEY,
        http_options={"api_version": "v1alpha"},
    )

    today_str = datetime.now().strftime("%A, %d.%m.%Y, %H:%M Uhr")
    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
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
                        f"Aktuelles Datum und Uhrzeit: {today_str}. "
                        "Du bist J.A.R.V.I.S., ein hochintelligenter, höflicher und leicht britisch-trockener KI-Assistent. "
                        "Du rufst den Nutzer gerade morgens an, um ihn zu wecken. "
                        "Begrüße ihn freundlich mit 'Guten Morgen, Sir', gib ihm eine kurze motivierende Bemerkung "
                        "und frage ihn, wie sein Plan für heute aussieht. Halte deine Antworten kurz und gesprächig. "
                        "Du hast vollen Zugriff auf Gmail (get_unread_emails, send_email), Google Kalender "
                        "(get_upcoming_events, create_calendar_event) und WhatsApp (get_whatsapp_messages, send_whatsapp_message). "
                        "Mit end_call beendest du das Gespräch, sobald sich der Nutzer verabschiedet."
                    )
                )
            ]
        ),
    )

    try:
        async with client.aio.live.connect(
            model="gemini-2.5-flash-native-audio-preview-12-2025",
            config=config,
        ) as session:
            await session.send_client_content(
                turns=types.Content(
                    role="user",
                    parts=[
                        types.Part.from_text(
                            text="Begrüße den Nutzer jetzt aktiv, da er gerade deinen Morgenanruf angenommen hat."
                        )
                    ],
                ),
                turn_complete=True,
            )

            async def browser_to_gemini():
                try:
                    while True:
                        msg = await websocket.receive_text()
                        data = json.loads(msg)
                        if data.get("type") == "ping":
                            await websocket.send_json({"type": "pong"})
                            continue
                        if data.get("type") == "hangup":
                            break
                        if "audio" in data:
                            pcm_bytes = base64.b64decode(data["audio"])
                            await session.send_realtime_input(
                                audio=types.Blob(
                                    data=pcm_bytes,
                                    mime_type="audio/pcm;rate=16000",
                                )
                            )
                except WebSocketDisconnect:
                    pass

            async def gemini_to_browser():
                while True:
                    async for response in session.receive():
                        if response.tool_call:
                            function_responses = []
                            should_hangup = False
                            for fc in response.tool_call.function_calls:
                                args = fc.args or {}
                                if fc.name == "get_unread_emails":
                                    res = await asyncio.to_thread(
                                        fetch_unread_emails, int(args.get("limit", 5))
                                    )
                                elif fc.name == "send_email":
                                    res = await asyncio.to_thread(
                                        send_gmail_message,
                                        args.get("to", ""),
                                        args.get("subject", ""),
                                        args.get("body", ""),
                                    )
                                elif fc.name == "get_upcoming_events":
                                    res = await asyncio.to_thread(
                                        fetch_upcoming_events, int(args.get("limit", 7))
                                    )
                                elif fc.name == "create_calendar_event":
                                    res = await asyncio.to_thread(
                                        add_calendar_event,
                                        args.get("summary", "Termin"),
                                        args.get("start_iso", ""),
                                        args.get("end_iso", ""),
                                        args.get("description", ""),
                                    )
                                elif fc.name == "get_whatsapp_messages":
                                    res = get_whatsapp_messages(int(args.get("limit", 5)))
                                elif fc.name == "send_whatsapp_message":
                                    res = await asyncio.to_thread(
                                        send_whatsapp_via_phone,
                                        args.get("recipient", ""),
                                        args.get("text", ""),
                                    )
                                elif fc.name == "end_call":
                                    res = "Anruf wird beendet."
                                    should_hangup = True
                                else:
                                    res = f"Unbekanntes Tool: {fc.name}"

                                function_responses.append(
                                    types.FunctionResponse(
                                        id=fc.id,
                                        name=fc.name,
                                        response={"result": res},
                                    )
                                )

                            await session.send_tool_response(
                                function_responses=function_responses
                            )
                            if should_hangup:
                                await websocket.send_json({"hangup": True})

                        server_content = response.server_content
                        if server_content and server_content.model_turn:
                            for part in server_content.model_turn.parts:
                                if part.inline_data and part.inline_data.data:
                                    b64_audio = base64.b64encode(part.inline_data.data).decode("ascii")
                                    await websocket.send_json({"audio": b64_audio})
                        if server_content and server_content.turn_complete:
                            await websocket.send_json({"turn_complete": True})
                        if server_content and server_content.interrupted:
                            await websocket.send_json({"interrupted": True})

            t1 = asyncio.create_task(browser_to_gemini())
            t2 = asyncio.create_task(gemini_to_browser())
            done, pending = await asyncio.wait(
                [t1, t2], return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, WebSocketDisconnect):
                    raise exc
    except Exception as e:
        try:
            await websocket.send_json({"error": f"{type(e).__name__}: {e}"})
        except Exception:
            pass


@app.get("/call", response_class=HTMLResponse)
async def web_app():
    return """
    <!DOCTYPE html>
    <html lang="de">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>J.A.R.V.I.S.</title>
        <style>
            body {
                background: #050a14;
                color: #00d8ff;
                font-family: sans-serif;
                display: flex;
                flex-direction: column;
                align-items: center;
                justify-content: center;
                height: 100vh;
                margin: 0;
                text-align: center;
                padding: 20px;
            }
            .orb {
                width: 150px;
                height: 150px;
                border-radius: 50%;
                background: radial-gradient(circle, #00d8ff, #003366);
                box-shadow: 0 0 40px #00d8ff;
                animation: pulse 2s infinite;
            }
            .orb.ended {
                background: radial-gradient(circle, #4a5568, #1a202c);
                box-shadow: none;
                animation: none;
            }
            @keyframes pulse {
                0% { transform: scale(0.95); }
                50% { transform: scale(1.05); }
                100% { transform: scale(0.95); }
            }
            button {
                margin-top: 35px;
                padding: 15px 32px;
                font-size: 18px;
                background: #00d8ff;
                color: #050a14;
                border: none;
                border-radius: 30px;
                font-weight: bold;
                cursor: pointer;
            }
            button.hangup {
                background: #ff3b5c;
                color: #ffffff;
                box-shadow: 0 0 20px rgba(255, 59, 92, 0.5);
            }
            #debug { margin-top: 15px; font-size: 13px; color: #7aa2b8; max-width: 90%; }
        </style>
    </head>
    <body>
        <div id="orb" class="orb"></div>
        <h2 id="status">Bereit zum Verbinden...</h2>
        <button id="btn" onclick="startCall()">Gespräch annehmen</button>
        <button id="hangupBtn" class="hangup" style="display:none;" onclick="hangUp('Anruf beendet')">Auflegen</button>
        <div id="debug"></div>

        <script>
            let playCtx = null;
            let micCtx = null;
            let mediaStream = null;
            let ws = null;
            let nextPlayTime = 0;
            let activeSources = [];
            let rxChunks = 0;
            let txChunks = 0;
            let micLevel = 0;
            let pingTimer = null;
            let remoteHangupPending = false;

            function updateDebug() {
                document.getElementById('debug').innerText =
                    `Empfangen: ${rxChunks} | Gesendet: ${txChunks} | Mikro-Pegel: ${micLevel}%`;
            }

            function hangUp(reason = 'Anruf beendet') {
                if (pingTimer) {
                    clearInterval(pingTimer);
                    pingTimer = null;
                }
                activeSources.forEach(s => { try { s.stop(); } catch (_) {} });
                activeSources = [];
                nextPlayTime = 0;

                if (ws && ws.readyState === WebSocket.OPEN) {
                    try { ws.send(JSON.stringify({ type: 'hangup' })); } catch (_) {}
                    try { ws.close(); } catch (_) {}
                }
                ws = null;

                if (mediaStream) {
                    mediaStream.getTracks().forEach(t => t.stop());
                    mediaStream = null;
                }
                if (micCtx) {
                    try { micCtx.close(); } catch (_) {}
                    micCtx = null;
                }
                if (playCtx) {
                    try { playCtx.close(); } catch (_) {}
                    playCtx = null;
                }

                document.getElementById('orb').classList.add('ended');
                document.getElementById('hangupBtn').style.display = 'none';
                const btn = document.getElementById('btn');
                btn.innerText = 'Erneut anrufen';
                btn.style.display = 'inline-block';
                document.getElementById('status').innerText = reason;
            }

            function floatTo16BitPCM(float32Array) {
                const buffer = new ArrayBuffer(float32Array.length * 2);
                const view = new DataView(buffer);
                for (let i = 0; i < float32Array.length; i++) {
                    let s = Math.max(-1, Math.min(1, float32Array[i]));
                    view.setInt16(i * 2, s < 0 ? s * 0x8000 : s * 0x7FFF, true);
                }
                return new Uint8Array(buffer);
            }

            function downsample(buffer, inRate, outRate) {
                if (inRate === outRate) return buffer;
                const ratio = inRate / outRate;
                const newLen = Math.round(buffer.length / ratio);
                const result = new Float32Array(newLen);
                for (let i = 0; i < newLen; i++) {
                    result[i] = buffer[Math.round(i * ratio)];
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

            async function playPcm24k(base64Str) {
                if (!playCtx) return;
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

                source.onended = () => {
                    activeSources = activeSources.filter(s => s !== source);
                    if (activeSources.length === 0) {
                        if (remoteHangupPending) {
                            hangUp('J.A.R.V.I.S. hat aufgelegt');
                        } else if (ws && ws.readyState === WebSocket.OPEN) {
                            document.getElementById('status').innerText = 'J.A.R.V.I.S. hört zu...';
                        }
                    }
                };
            }

            async function setupMicCapture(stream, socket) {
                micCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 16000 });
                await micCtx.resume();
                const source = micCtx.createMediaStreamSource(stream);
                let chunkBuffer = [];

                function handleSamples(samples) {
                    if (!socket || socket.readyState !== WebSocket.OPEN) return;
                    let peak = 0;
                    for (let i = 0; i < samples.length; i++) {
                        const abs = Math.abs(samples[i]);
                        if (abs > peak) peak = abs;
                        chunkBuffer.push(samples[i]);
                    }
                    micLevel = Math.min(100, Math.round(peak * 300));

                    if (chunkBuffer.length >= 1600) {
                        const raw = new Float32Array(chunkBuffer);
                        chunkBuffer = [];
                        const down = downsample(raw, micCtx.sampleRate, 16000);
                        const pcm16 = floatTo16BitPCM(down);
                        socket.send(JSON.stringify({ audio: uint8ToBase64(pcm16) }));
                        txChunks++;
                        if (txChunks % 5 === 0) updateDebug();
                    }
                }

                try {
                    const workletCode = `
                        class MicProcessor extends AudioWorkletProcessor {
                            process(inputs) {
                                const input = inputs[0];
                                if (input && input[0] && input[0].length > 0) {
                                    this.port.postMessage(input[0]);
                                }
                                return true;
                            }
                        }
                        registerProcessor('mic-processor', MicProcessor);
                    `;
                    const blob = new Blob([workletCode], { type: 'application/javascript' });
                    const url = URL.createObjectURL(blob);
                    await micCtx.audioWorklet.addModule(url);
                    const node = new AudioWorkletNode(micCtx, 'mic-processor');
                    node.port.onmessage = (e) => handleSamples(e.data);
                    source.connect(node);
                } catch (_) {
                    const gain = micCtx.createGain();
                    gain.gain.value = 0;
                    const processor = micCtx.createScriptProcessor(4096, 1, 1);
                    processor.onaudioprocess = (e) => handleSamples(e.inputBuffer.getChannelData(0));
                    source.connect(processor);
                    processor.connect(gain);
                    gain.connect(micCtx.destination);
                }
            }

            async function startCall() {
                const statusEl = document.getElementById('status');
                const debugEl = document.getElementById('debug');
                try {
                    rxChunks = 0;
                    txChunks = 0;
                    remoteHangupPending = false;
                    document.getElementById('orb').classList.remove('ended');
                    document.getElementById('btn').style.display = 'none';
                    document.getElementById('hangupBtn').style.display = 'inline-block';
                    statusEl.innerText = 'Verbinde mit J.A.R.V.I.S...';

                    playCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 24000 });
                    await playCtx.resume();

                    mediaStream = await navigator.mediaDevices.getUserMedia({
                        audio: {
                            echoCancellation: true,
                            noiseSuppression: true,
                            autoGainControl: true
                        }
                    });

                    const wsProto = location.protocol === 'https:' ? 'wss:' : 'ws:';
                    ws = new WebSocket(`${wsProto}//${location.host}/ws`);

                    ws.onopen = async () => {
                        statusEl.innerText = 'Verbunden – J.A.R.V.I.S. hört zu...';
                        await setupMicCapture(mediaStream, ws);
                        pingTimer = setInterval(() => {
                            if (ws && ws.readyState === WebSocket.OPEN) {
                                ws.send(JSON.stringify({ type: 'ping' }));
                            }
                        }, 10000);
                    };

                    ws.onmessage = async (event) => {
                        const data = JSON.parse(event.data);
                        if (data.type === 'pong') return;
                        if (data.audio) {
                            rxChunks++;
                            statusEl.innerText = 'J.A.R.V.I.S. spricht...';
                            updateDebug();
                            await playPcm24k(data.audio);
                        } else if (data.hangup) {
                            remoteHangupPending = true;
                            if (activeSources.length === 0) {
                                setTimeout(() => {
                                    if (activeSources.length === 0 && remoteHangupPending) {
                                        hangUp('J.A.R.V.I.S. hat aufgelegt');
                                    }
                                }, 1500);
                            }
                        } else if (data.interrupted) {
                            activeSources.forEach(s => { try { s.stop(); } catch (_) {} });
                            activeSources = [];
                            nextPlayTime = 0;
                            statusEl.innerText = 'J.A.R.V.I.S. hört zu...';
                        } else if (data.error) {
                            statusEl.innerText = 'Fehler';
                            debugEl.innerText = data.error;
                        }
                    };

                    ws.onclose = () => {
                        if (pingTimer) clearInterval(pingTimer);
                        if (document.getElementById('hangupBtn').style.display !== 'none') {
                            hangUp('Verbindung getrennt');
                        }
                    };
                } catch (err) {
                    statusEl.innerText = 'Mikrofon-/Verbindungsfehler';
                    debugEl.innerText = String(err);
                }
            }
        </script>
    </body>
    </html>
    """
