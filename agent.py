import asyncio
import json
import logging
import os
import ssl
import certifi
from typing import Optional

from dotenv import load_dotenv

# Patch SSL before any network import
_orig_ssl = ssl.create_default_context
def _certifi_ssl(purpose=ssl.Purpose.SERVER_AUTH, **kwargs):
    if not kwargs.get("cafile") and not kwargs.get("capath") and not kwargs.get("cadata"):
        kwargs["cafile"] = certifi.where()
    return _orig_ssl(purpose, **kwargs)
ssl.create_default_context = _certifi_ssl

from livekit import agents, api, rtc
from livekit.agents import Agent, AgentSession, RoomInputOptions
try:
    from livekit.agents import RoomOptions as _RoomOptions  # noqa: F401
    _HAS_ROOM_OPTIONS = True
except ImportError:
    _HAS_ROOM_OPTIONS = False
from livekit.plugins import noise_cancellation, silero  # noqa: F401

from db import init_db, log_error, get_enabled_tools
from prompts import build_prompt
from tools import AppointmentTools

load_dotenv(".env")
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("outbound-agent")

SIP_DOMAIN = os.getenv("VOBIZ_SIP_DOMAIN", "")


async def _log(level: str, msg: str, detail: str = "") -> None:
    if level == "info":      logger.info(msg)
    elif level == "warning": logger.warning(msg)
    else:                    logger.error(msg)
    try:
        await log_error("agent", msg, detail, level)
    except Exception:
        pass


def load_db_settings_to_env() -> None:
    """Load Supabase settings table into os.environ before worker starts."""
    url = os.getenv("SUPABASE_URL", "")
    key = os.getenv("SUPABASE_SERVICE_KEY", "")
    if not url or not key:
        return
    try:
        from supabase import create_client
        client = create_client(url, key)
        result = client.table("settings").select("key, value").execute()
        for row in (result.data or []):
            if row.get("value"):
                os.environ[row["key"]] = row["value"]
    except Exception as exc:
        logger.warning("Could not load settings from Supabase: %s", exc)


# ── Import Google plugin paths ───────────────────────────────────────────────
_google_realtime = None
_google_types = None
try:
    from livekit.plugins import google as _lk_google
    _google_realtime = getattr(_lk_google.beta, "realtime", None) or getattr(_lk_google, "realtime", None)
except Exception as _e:
    logger.warning("Could not import livekit.plugins.google: %s", _e)

try:
    from google.genai import types as _google_types
except Exception as _e:
    logger.warning("Could not import google.genai types: %s", _e)


class OutboundAssistant(Agent):
    """Agent subclass used by the AgentSession. Tools are passed at session start."""

    def __init__(self, instructions: str):
        super().__init__(instructions=instructions, tools=[])


def _build_session(tools: list, system_prompt: str) -> AgentSession:
    """Construct an AgentSession with Gemini Live realtime model + all 3 silence-prevention configs."""
    model_name = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-live-preview")
    voice      = os.getenv("GEMINI_TTS_VOICE", "Aoede")
    api_key    = os.getenv("GOOGLE_API_KEY", "")

    if _google_realtime is None or _google_types is None:
        raise RuntimeError("livekit-plugins-google or google.genai not available — cannot start realtime session")

    _gt = _google_types

    # Three mandatory silence-prevention configs:
    session_resumption = _gt.SessionResumptionConfig(transparent=True)
    context_window_compression = _gt.ContextWindowCompressionConfig(
        trigger_tokens=25600,
        sliding_window=_gt.SlidingWindow(target_tokens=12800),
    )
    realtime_input_config = _gt.RealtimeInputConfig(
        automatic_activity_detection=_gt.AutomaticActivityDetection(
            end_of_speech_sensitivity=_gt.EndSensitivity.END_SENSITIVITY_LOW,
            silence_duration_ms=2000,
            prefix_padding_ms=200,
        ),
    )

    # 2.5 native-audio models require response_modalities=["AUDIO"] explicitly
    # and only support a specific set of voices (Aoede, Puck, Charon, Kore, Fenrir, Leda, Orus, Zephyr)
    _is_native_audio = "native-audio" in model_name or "native_audio" in model_name
    _native_audio_voices = {"Aoede", "Puck", "Charon", "Kore", "Fenrir", "Leda", "Orus", "Zephyr"}
    _effective_voice = voice if not _is_native_audio or voice in _native_audio_voices else "Aoede"

    _model_kwargs: dict = dict(
        model=model_name,
        voice=_effective_voice,
        api_key=api_key,
        instructions=system_prompt,
        temperature=0.7,
        session_resumption=session_resumption,
        context_window_compression=context_window_compression,
        realtime_input_config=realtime_input_config,
    )
    if _is_native_audio:
        _model_kwargs["modalities"] = ["AUDIO"]

    realtime_model = _google_realtime.RealtimeModel(**_model_kwargs)

    session = AgentSession(
        llm=realtime_model,
        tools=tools,
    )
    return session


async def entrypoint(ctx: agents.JobContext) -> None:
    """Main worker entrypoint — dispatched by server for each outbound call."""
    await ctx.connect()

    # ── Parse dispatch metadata ──────────────────────────────────────────────
    metadata: dict = {}
    try:
        if ctx.job and ctx.job.metadata:
            metadata = json.loads(ctx.job.metadata)
    except Exception as exc:
        await _log("warning", f"Could not parse job metadata: {exc}")

    phone_number  = metadata.get("phone_number")
    lead_name     = metadata.get("lead_name", "there")
    business_name = metadata.get("business_name", "our company")
    service_type  = metadata.get("service_type", "our service")
    custom_prompt = metadata.get("system_prompt")

    # Apply per-call overrides from agent profile
    if metadata.get("voice_override"):
        os.environ["GEMINI_TTS_VOICE"] = metadata["voice_override"]
    if metadata.get("model_override"):
        os.environ["GEMINI_MODEL"] = metadata["model_override"]
    tools_override_raw = metadata.get("tools_override")
    enabled_tools: list = []
    if tools_override_raw:
        try:
            parsed = json.loads(tools_override_raw) if isinstance(tools_override_raw, str) else tools_override_raw
            if isinstance(parsed, list):
                enabled_tools = parsed
        except Exception:
            pass
    if not enabled_tools:
        try:
            enabled_tools = await get_enabled_tools()
        except Exception:
            enabled_tools = []

    system_prompt = build_prompt(
        lead_name=lead_name,
        business_name=business_name,
        service_type=service_type,
        custom_prompt=custom_prompt,
    )

    await _log("info", f"Entrypoint started — phone={phone_number} lead={lead_name}")

    # ── Build tool context (logging start/end of call uses this) ─────────────
    tool_ctx = AppointmentTools(ctx, phone_number=phone_number, lead_name=lead_name)

    # ── Dial-First Pattern (Rule 1): dial the SIP participant and wait until answered ──
    trunk_provider = (metadata.get("trunk_provider_override") or "vobiz").lower()
    if trunk_provider == "twilio":
        trunk_id = os.getenv("TWILIO_OUTBOUND_TRUNK_ID", "")
        trunk_label = "Twilio"
    else:
        trunk_id = os.getenv("OUTBOUND_TRUNK_ID", "")
        trunk_label = "Vobiz"
    if phone_number:
        if not trunk_id:
            await _log("error", f"{trunk_label} trunk ID not configured — cannot dial")
            return
        try:
            await _log("info", f"Dialing {phone_number} via {trunk_label} trunk {trunk_id}...")
            await ctx.api.sip.create_sip_participant(
                api.CreateSIPParticipantRequest(
                    room_name=ctx.room.name,
                    sip_trunk_id=trunk_id,
                    sip_call_to=phone_number,
                    participant_identity=f"sip_{phone_number}",
                    wait_until_answered=True,
                )
            )
            await _log("info", f"{phone_number} picked up, starting AI session now")
        except api.TwirpError as exc:
            await _log("error", f"SIP dial failed: {exc.message}", str(exc))
            return
        except Exception as exc:
            await _log("error", f"SIP dial failed: {exc}")
            return

    # ── Build and start Gemini Live ──────────────────────────────────────────
    gemini_model = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-live-preview")
    await _log("info", f"Building AI session — model={gemini_model}")
    active_tools = tool_ctx.build_tool_list(enabled_tools)
    await _log("info", f"Tools loaded: {[t.__name__ for t in active_tools]}")
    session = _build_session(tools=active_tools, system_prompt=system_prompt)

    # Use RoomOptions if available (non-deprecated), else fall back
    # NEVER use close_on_disconnect=True with SIP — drops on any audio blip
    if _HAS_ROOM_OPTIONS:
        from livekit.agents import RoomOptions as _RO
        _session_kwargs = dict(
            room=ctx.room,
            agent=OutboundAssistant(instructions=system_prompt),
            room_options=_RO(input_options=RoomInputOptions(noise_cancellation=noise_cancellation.BVCTelephony())),
        )
    else:
        _session_kwargs = dict(
            room=ctx.room,
            agent=OutboundAssistant(instructions=system_prompt),
            room_input_options=RoomInputOptions(noise_cancellation=noise_cancellation.BVCTelephony()),
        )

    await session.start(**_session_kwargs)
    await _log("info", "Agent session started — AI ready, generating greeting")

    # ── Optional S3 recording ────────────────────────────────────────────────
    if phone_number:
        _aws_key    = os.getenv("S3_ACCESS_KEY_ID") or os.getenv("AWS_ACCESS_KEY_ID", "")
        _aws_secret = os.getenv("S3_SECRET_ACCESS_KEY") or os.getenv("AWS_SECRET_ACCESS_KEY", "")
        _aws_bucket = os.getenv("S3_BUCKET") or os.getenv("AWS_BUCKET_NAME", "")
        _s3_endpoint = os.getenv("S3_ENDPOINT_URL") or os.getenv("S3_ENDPOINT", "")
        _s3_region  = os.getenv("S3_REGION") or os.getenv("AWS_REGION", "ap-northeast-1")
        if _aws_key and _aws_secret and _aws_bucket:
            try:
                _recording_path = f"recordings/{ctx.room.name}.ogg"
                _egress_req = api.RoomCompositeEgressRequest(
                    room_name=ctx.room.name, audio_only=True,
                    file_outputs=[api.EncodedFileOutput(
                        file_type=api.EncodedFileType.OGG, filepath=_recording_path,
                        s3=api.S3Upload(access_key=_aws_key, secret=_aws_secret,
                                        bucket=_aws_bucket, region=_s3_region, endpoint=_s3_endpoint),
                    )],
                )
                _egress = await ctx.api.egress.start_room_composite_egress(_egress_req)
                _s3_ep = _s3_endpoint.rstrip("/")
                tool_ctx.recording_url = (f"{_s3_ep}/{_aws_bucket}/{_recording_path}"
                                           if _s3_ep else f"s3://{_aws_bucket}/{_recording_path}")
                await _log("info", f"Recording started: egress={_egress.egress_id}")
            except Exception as _exc:
                await _log("warning", f"Recording start failed (non-fatal): {_exc}")

    # ── Greeting ─────────────────────────────────────────────────────────────
    # gemini-3.1 and gemini-2.5 native-audio speak autonomously from system prompt.
    # generate_reply() is blocked by the plugin for these models — skip it entirely.
    _active_model = os.getenv("GEMINI_MODEL", "")
    if "3.1" in _active_model or "2.5" in _active_model:
        await _log("info", "Gemini native-audio: model will greet autonomously from system prompt")
    else:
        greeting = (
            f"The call just connected. Greet the lead and ask if you're speaking with {lead_name}."
            if phone_number else "Greet the caller warmly."
        )
        try:
            await session.generate_reply(instructions=greeting)
        except Exception as _gr_exc:
            await _log("warning", f"generate_reply failed: {_gr_exc}")

    # ── Keep session alive until SIP participant actually leaves ─────────────
    # Without this block, the entrypoint returns and the process spins down.
    # We watch participant_disconnected for the specific SIP identity.
    if phone_number:
        _sip_identity = f"sip_{phone_number}"
        _disconnect_event = asyncio.Event()

        def _on_participant_disconnected(participant: rtc.RemoteParticipant):
            if participant.identity == _sip_identity:
                _disconnect_event.set()
        def _on_disconnected(*args, **kwargs):
            _disconnect_event.set()

        ctx.room.on("participant_disconnected", _on_participant_disconnected)
        ctx.room.on("disconnected", _on_disconnected)

        try:
            await asyncio.wait_for(_disconnect_event.wait(), timeout=3600)
        except asyncio.TimeoutError:
            await _log("warning", "Call reached 1-hour safety timeout — shutting down")

        await _log("info", f"SIP participant disconnected — ending session for {phone_number}")
        try:
            await session.aclose()
        except Exception:
            pass
    else:
        _done = asyncio.Event()
        ctx.room.on("disconnected", lambda *a, **k: _done.set())
        try:
            await asyncio.wait_for(_done.wait(), timeout=3600)
        except asyncio.TimeoutError:
            pass


if __name__ == "__main__":
    init_db()
    load_db_settings_to_env()
    agents.cli.run_app(
        agents.WorkerOptions(entrypoint_fnc=entrypoint, agent_name="outbound-caller")
    )
