import os
import requests
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from livekit import api

app = FastAPI()

NTFY_TOPIC = os.getenv("NTFY_TOPIC")
APP_URL = os.getenv("APP_URL")

@app.get("/wake-up")
def trigger_morning_call():
    requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data="Eingehender Anruf von J.A.R.V.I.S. – Tippen zum Abheben.".encode("utf-8"),
        headers={
            "Title": "J.A.R.V.I.S. ruft an...",
            "Priority": "urgent",
            "Tags": "telephone_receiver",
            "Click": f"{APP_URL}/call",
            "Actions": f"view, Abheben, {APP_URL}/call"
        }
    )
    return {"status": "Anruf-Signal an Handy gesendet"}

@app.get("/call", response_class=HTMLResponse)
def web_app():
    token = api.AccessToken(
        os.getenv("LIVEKIT_API_KEY"),
        os.getenv("LIVEKIT_API_SECRET")
    ).with_identity("user").with_grants(
        api.VideoGrants(room_join=True, room="jarvis-morning")
    ).to_jwt()

    lk_url = os.getenv("LIVEKIT_URL")

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>J.A.R.V.I.S.</title>
        <script src="https://cdn.jsdelivr.net/npm/livekit-client/dist/livekit-client.umd.min.js"></script>
        <style>
            body {{ background: #050a14; color: #00d8ff; font-family: sans-serif; display: flex; flex-direction: column; align-items: center; justify-content: center; height: 100vh; margin: 0; }}
            .orb {{ width: 150px; height: 150px; border-radius: 50%; background: radial-gradient(circle, #00d8ff, #003366); box-shadow: 0 0 40px #00d8ff; animation: pulse 2s infinite; }}
            @keyframes pulse {{ 0% {{ transform: scale(0.95); }} 50% {{ transform: scale(1.05); }} 100% {{ transform: scale(0.95); }} }}
            button {{ margin-top: 40px; padding: 15px 30px; font-size: 18px; background: #00d8ff; border: none; border-radius: 30px; font-weight: bold; cursor: pointer; }}
        </style>
    </head>
    <body>
        <div class="orb"></div>
        <h2 id="status">Bereit zum Verbinden...</h2>
        <button id="btn" onclick="connect()">Gespräch annehmen</button>

        <script>
            async function connect() {{
                document.getElementById('btn').style.display = 'none';
                document.getElementById('status').innerText = 'Verbinde mit J.A.R.V.I.S...';
                
                const room = new LivekitClient.Room();
                room.on(LivekitClient.RoomEvent.TrackSubscribed, (track) => {{
                    if (track.kind === 'audio') {{
                        const element = track.attach();
                        document.body.appendChild(element);
                    }}
                }});

                await room.connect('{lk_url}', '{token}');
                await room.localParticipant.setMicrophoneEnabled(true);
                document.getElementById('status').innerText = 'J.A.R.V.I.S. hört zu...';
            }}
        </script>
    </body>
    </html>
    """
