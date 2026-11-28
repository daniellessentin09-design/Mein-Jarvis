import asyncio
import os
import time
import traceback
from contextlib import asynccontextmanager
import requests
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from livekit import agents, api
from livekit.agents import Agent, AgentSession, JobExecutorType, WorkerOptions
from livekit.agents.worker import Worker
from livekit.plugins import google

load_dotenv()

NTFY_TOPIC = os.getenv("NTFY_TOPIC", "").strip()
APP_URL = os.getenv("APP_URL", "").strip().rstrip("/")


class JarvisAssistant(Agent):
    def __init__(self) -> None:
        super().__init__(
            instructions=(
                "Du bist J.A.R.V.I.S., ein hochintelligenter, höflicher und leicht britisch-trockener KI-Assistent. "
                "Du rufst den Nutzer gerade morgens an, um ihn zu wecken. "
                "Begrüße ihn freundlich mit 'Guten Morgen, Sir', gib ihm eine kurze motivierende Bemerkung "
                "und frage ihn, wie sein Plan für heute aussieht. Halte deine Antworten kurz und gesprächig."
            )
        )


async def entrypoint(ctx: agents.JobContext):
    await ctx.connect()

    session = AgentSession(
        llm=google.beta.realtime.RealtimeModel(
            model="gemini-2.5-flash-native-audio-preview-12-2025",
            voice="Puck",
        )
    )

    await session.start(room=ctx.room, agent=JarvisAssistant())

    await session.generate_reply(
        instructions="Begrüße den Nutzer jetzt aktiv, da er gerade deinen Morgenanruf angenommen hat."
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    worker = Worker(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            agent_name="jarvis-agent",
            job_executor_type=JobExecutorType.THREAD,
            load_threshold=1.0,
            num_idle_processes=0,
            initialize_process_timeout=60.0,
            port=0,
        )
    )
    worker_task = asyncio.create_task(worker.run())
    try:
        yield
    finally:
        await worker.aclose()
        worker_task.cancel()


app = FastAPI(lifespan=lifespan)


@app.get("/")
def health_check():
    return {"status": "J.A.R.V.I.S. Server ist online"}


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


@app.get("/call", response_class=HTMLResponse)
async def web_app():
    try:
        lk_url = os.getenv("LIVEKIT_URL", "").strip()
        lk_key = os.getenv("LIVEKIT_API_KEY", "").strip()
        lk_secret = os.getenv("LIVEKIT_API_SECRET", "").strip()

        room_name = f"jarvis-{int(time.time())}"

        lkapi = api.LiveKitAPI(lk_url, lk_key, lk_secret)
        try:
            await lkapi.room.create_room(api.CreateRoomRequest(name=room_name))
            await lkapi.agent_dispatch.create_dispatch(
                api.CreateAgentDispatchRequest(
                    agent_name="jarvis-agent",
                    room=room_name,
                )
            )
        finally:
            await lkapi.aclose()

        token = (
            api.AccessToken(lk_key, lk_secret)
            .with_identity("user")
            .with_grants(api.VideoGrants(room_join=True, room=room_name))
            .to_jwt()
        )

        return f"""
        <!DOCTYPE html>
        <html lang="de">
        <head>
            <meta charset="UTF-8">
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <title>J.A.R.V.I.S.</title>
            <script src="https://cdn.jsdelivr.net/npm/livekit-client/dist/livekit-client.umd.min.js"></script>
            <style>
                body {{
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
                }}
                .orb {{
                    width: 150px;
                    height: 150px;
                    border-radius: 50%;
                    background: radial-gradient(circle, #00d8ff, #003366);
                    box-shadow: 0 0 40px #00d8ff;
                    animation: pulse 2s infinite;
                }}
                @keyframes pulse {{
                    0% {{ transform: scale(0.95); }}
                    50% {{ transform: scale(1.05); }}
                    100% {{ transform: scale(0.95); }}
                }}
                button {{
                    margin-top: 40px;
                    padding: 15px 30px;
                    font-size: 18px;
                    background: #00d8ff;
                    color: #050a14;
                    border: none;
                    border-radius: 30px;
                    font-weight: bold;
                    cursor: pointer;
                }}
                #debug {{ margin-top: 15px; font-size: 13px; color: #7aa2b8; max-width: 90%; }}
            </style>
        </head>
        <body>
            <div class="orb"></div>
            <h2 id="status">Bereit zum Verbinden...</h2>
            <button id="btn" onclick="connect()">Gespräch annehmen</button>
            <div id="debug">Raum: {room_name}</div>

            <script>
                async function connect() {{
                    const statusEl = document.getElementById('status');
                    const debugEl = document.getElementById('debug');
                    try {{
                        document.getElementById('btn').style.display = 'none';
                        statusEl.innerText = 'Verbinde mit LiveKit...';
                        
                        const room = new LivekitClient.Room();
                        
                        room.on(LivekitClient.RoomEvent.ParticipantConnected, (p) => {{
                            debugEl.innerText = 'J.A.R.V.I.S. ist beigetreten (' + p.identity + ')';
                        }});

                        room.on(LivekitClient.RoomEvent.TrackSubscribed, (track) => {{
                            if (track.kind === 'audio') {{
                                const element = track.attach();
                                element.autoplay = true;
                                document.body.appendChild(element);
                                element.play().catch(e => debugEl.innerText = 'Audio-Blockade: ' + e);
                                statusEl.innerText = 'J.A.R.V.I.S. spricht...';
                            }}
                        }});

                        await room.connect('{lk_url}', '{token}');
                        await room.startAudio();
                        await room.localParticipant.setMicrophoneEnabled(true);
                        statusEl.innerText = 'Verbunden – warte auf J.A.R.V.I.S...';
                    }} catch (err) {{
                        statusEl.innerText = 'Verbindungsfehler';
                        debugEl.innerText = String(err);
                    }}
                }}
            </script>
        </body>
        </html>
        """
    except Exception:
        return HTMLResponse(f"<pre>{traceback.format_exc()}</pre>", status_code=500)
