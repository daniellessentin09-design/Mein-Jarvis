import asyncio
import base64
import json
import os
import requests
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from google import genai
from google.genai import types

app = FastAPI()

NTFY_TOPIC = os.getenv("NTFY_TOPIC", "").strip()
APP_URL = os.getenv("APP_URL", "").strip().rstrip("/")
GOOGLE_API_KEY = (os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip()


@app.get("/")
def health_check():
    return {"status": "J.A.R.V.I.S. Server ist online (Lightweight Live Mode)"}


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

    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Puck")
            )
        ),
        system_instruction=types.Content(
            parts=[
                types.Part.from_text(
                    text=(
                        "Du bist J.A.R.V.I.S., ein hochintelligenter, höflicher und leicht britisch-trockener KI-Assistent. "
                        "Du rufst den Nutzer gerade morgens an, um ihn zu wecken. "
                        "Begrüße ihn freundlich mit 'Guten Morgen, Sir', gib ihm eine kurze motivierende Bemerkung "
                        "und frage ihn, wie sein Plan für heute aussieht. Halte deine Antworten kurz und gesprächig."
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
            await session.send(
                input="Begrüße den Nutzer jetzt aktiv, da er gerade deinen Morgenanruf angenommen hat.",
                end_of_turn=True,
            )

            async def browser_to_gemini():
                try:
                    while True:
                        msg = await websocket.receive_text()
                        data = json.loads(msg)
                        if "audio" in data:
                            pcm_bytes = base64.b64decode(data["audio"])
                            await session.send(
                                input={"data": pcm_bytes, "mime_type": "audio/pcm;rate=16000"}
                            )
                except WebSocketDisconnect:
                    pass

            async def gemini_to_browser():
                async for response in session.receive():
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

            await asyncio.gather(browser_to_gemini(), gemini_to_browser())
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
            @keyframes pulse {
                0% { transform: scale(0.95); }
                50% { transform: scale(1.05); }
                100% { transform: scale(0.95); }
            }
            button {
                margin-top: 40px;
                padding: 15px 30px;
                font-size: 18px;
                background: #00d8ff;
                color: #050a14;
                border: none;
                border-radius: 30px;
                font-weight: bold;
                cursor: pointer;
            }
            #debug { margin-top: 15px; font-size: 13px; color: #7aa2b8; max-width: 90%; }
        </style>
    </head>
    <body>
        <div class="orb"></div>
        <h2 id="status">Bereit zum Verbinden...</h2>
        <button id="btn" onclick="startCall()">Gespräch annehmen</button>
        <div id="debug"></div>

        <script>
            let audioCtx;
            let nextPlayTime = 0;
            let activeSources = [];
            let chunkCount = 0;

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
                if (audioCtx.state === 'suspended') {
                    await audioCtx.resume();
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

                const audioBuffer = audioCtx.createBuffer(1, float32.length, 24000);
                audioBuffer.getChannelData(0).set(float32);

                const source = audioCtx.createBufferSource();
                source.buffer = audioBuffer;
                source.connect(audioCtx.destination);

                const now = audioCtx.currentTime;
                if (nextPlayTime < now) nextPlayTime = now;
                source.start(nextPlayTime);
                nextPlayTime += audioBuffer.duration;
                activeSources.push(source);

                source.onended = () => {
                    activeSources = activeSources.filter(s => s !== source);
                    if (activeSources.length === 0) {
                        document.getElementById('status').innerText = 'J.A.R.V.I.S. hört zu...';
                    }
                };
            }

            async function startCall() {
                const statusEl = document.getElementById('status');
                const debugEl = document.getElementById('debug');
                try {
                    document.getElementById('btn').style.display = 'none';
                    statusEl.innerText = 'Verbinde mit J.A.R.V.I.S...';

                    audioCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 24000 });
                    await audioCtx.resume();

                    const stream = await navigator.mediaDevices.getUserMedia({
                        audio: {
                            echoCancellation: true,
                            noiseSuppression: true,
                            autoGainControl: true
                        }
                    });

                    const wsProto = location.protocol === 'https:' ? 'wss:' : 'ws:';
                    const ws = new WebSocket(`${wsProto}//${location.host}/ws`);

                    ws.onopen = () => {
                        statusEl.innerText = 'Verbunden – J.A.R.V.I.S. hört zu...';
                        const micSource = audioCtx.createMediaStreamSource(stream);
                        const processor = audioCtx.createScriptProcessor(4096, 1, 1);
                        processor.onaudioprocess = (e) => {
                            if (ws.readyState !== WebSocket.OPEN) return;
                            const input = e.inputBuffer.getChannelData(0);
                            const down = downsample(input, audioCtx.sampleRate, 16000);
                            const pcm16 = floatTo16BitPCM(down);
                            ws.send(JSON.stringify({ audio: uint8ToBase64(pcm16) }));
                        };
                        micSource.connect(processor);
                        processor.connect(audioCtx.destination);
                    };

                    ws.onmessage = async (event) => {
                        const data = JSON.parse(event.data);
                        if (data.audio) {
                            chunkCount++;
                            statusEl.innerText = 'J.A.R.V.I.S. spricht...';
                            debugEl.innerText = `Audio-Pakete: ${chunkCount} | Audio-Status: ${audioCtx.state}`;
                            await playPcm24k(data.audio);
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
                        statusEl.innerText = 'Verbindung getrennt';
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
