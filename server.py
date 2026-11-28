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
            let playCtx;
            let micCtx;
            let nextPlayTime = 0;
            let activeSources = [];
            let rxChunks = 0;
            let txChunks = 0;
            let micLevel = 0;
            let pingTimer = null;

            function updateDebug() {
                document.getElementById('debug').innerText =
                    `Empfangen: ${rxChunks} | Gesendet: ${txChunks} | Mikro-Pegel: ${micLevel}%`;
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
                        document.getElementById('status').innerText = 'J.A.R.V.I.S. hört zu...';
                    }
                };
            }

            async function setupMicCapture(stream, ws) {
                micCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 16000 });
                await micCtx.resume();
                const source = micCtx.createMediaStreamSource(stream);
                let chunkBuffer = [];

                function handleSamples(samples) {
                    if (ws.readyState !== WebSocket.OPEN) return;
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
                        ws.send(JSON.stringify({ audio: uint8ToBase64(pcm16) }));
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
                    document.getElementById('btn').style.display = 'none';
                    statusEl.innerText = 'Verbinde mit J.A.R.V.I.S...';

                    playCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 24000 });
                    await playCtx.resume();

                    const stream = await navigator.mediaDevices.getUserMedia({
                        audio: {
                            echoCancellation: true,
                            noiseSuppression: true,
                            autoGainControl: true
                        }
                    });

                    const wsProto = location.protocol === 'https:' ? 'wss:' : 'ws:';
                    const ws = new WebSocket(`${wsProto}//${location.host}/ws`);

                    ws.onopen = async () => {
                        statusEl.innerText = 'Verbunden – J.A.R.V.I.S. hört zu...';
                        await setupMicCapture(stream, ws);
                        pingTimer = setInterval(() => {
                            if (ws.readyState === WebSocket.OPEN) {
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
