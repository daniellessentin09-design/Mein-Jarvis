import os
from dotenv import load_dotenv
from livekit import agents
from livekit.agents import AgentSession, Agent
from livekit.plugins import google

load_dotenv()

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

if __name__ == "__main__":
    agents.cli.run_app(
        agents.WorkerOptions(
            entrypoint_fnc=entrypoint,
            agent_name="jarvis-agent",
            load_threshold=1.0,
            num_idle_processes=0,
            initialize_process_timeout=60.0,
        )
    )
