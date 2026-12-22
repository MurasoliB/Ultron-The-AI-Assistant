"""
cloud_server.py — Cloud-Hosted ULTRON AI Assistant (FastAPI + Web HUD + Edge-TTS + WebSocket Laptop Bridge).

Deploy for free on Hugging Face Spaces (16 GB RAM, 2 vCPU, Docker), Render, or Koyeb.
All AI reasoning, Gmail automation, MCP web search, speech-to-text, Edge-TTS neural voice,
conversation history, memory, and browser HUD run 100% in the cloud.

Optionally connect `laptop_bridge.py` over `/ws/bridge` so Cloud ULTRON can also inspect
the laptop's live windows or run Windows desktop actions remotely with ~20 MB local RAM.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional

from dotenv import load_dotenv
load_dotenv()

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

import actions
import assistant
import brain
from cloud_memory import cerebro
import screen_vision
import telegram_bot
from tool_registry import tool_registry
from ultron_modules import ultron_suite

try:
    import edge_tts
    EDGE_TTS_AVAILABLE = True
except ImportError:
    edge_tts = None
    EDGE_TTS_AVAILABLE = False

try:
    from google.genai import types as genai_types
except Exception:
    genai_types = None

_BASE_DIR = Path(__file__).resolve().parent
_CLOUD_HTML_PATH = _BASE_DIR / "cloud_ui.html"

# Session signing secret (persists per container boot or from env)
_SIGNING_SECRET = (
    os.getenv("ULTRON_CLOUD_SECRET")
    or os.getenv("ULTRON_CLOUD_PASSWORD")
    or secrets.token_hex(32)
).encode("utf-8")

_server_loop: Optional[asyncio.AbstractEventLoop] = None
_bridge_ws: Optional[WebSocket] = None
_bridge_pending: Dict[str, asyncio.Future] = {}
_bridge_latest_context: str = ""


def _cloud_password() -> str:
    return (os.getenv("ULTRON_CLOUD_PASSWORD") or "").strip()


def _bridge_token() -> str:
    return (os.getenv("ULTRON_BRIDGE_TOKEN") or _cloud_password() or "").strip()


def _make_session_token(password: str) -> str:
    sig = hmac.new(_SIGNING_SECRET, password.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"ultron1.{sig}"


def _is_token_valid(authorization: Optional[str], ultron_token: Optional[str] = None) -> bool:
    pw = _cloud_password()
    if not pw:
        return True
    expected = _make_session_token(pw)
    for candidate in (ultron_token, authorization):
        if not candidate:
            continue
        tok = candidate.strip()
        if tok.lower().startswith("bearer "):
            tok = tok[7:].strip()
        if hmac.compare_digest(tok, expected):
            return True
    return False


def require_auth(
    authorization: Optional[str] = Header(default=None),
    x_ultron_token: Optional[str] = Header(default=None),
) -> None:
    if not _is_token_valid(authorization, x_ultron_token):
        raise HTTPException(status_code=401, detail="Authentication required.")


async def _bridge_rpc(method: str, params: Dict[str, Any], timeout: float = 15.0) -> Any:
    global _bridge_ws
    if _bridge_ws is None or _server_loop is None:
        return None
    req_id = str(uuid.uuid4())
    fut = _server_loop.create_future()
    _bridge_pending[req_id] = fut
    try:
        await _bridge_ws.send_text(
            json.dumps({"type": "rpc", "id": req_id, "method": method, "params": params})
        )
        return await asyncio.wait_for(fut, timeout=timeout)
    except Exception as err:
        print(f"[CloudBridge] RPC {method} failed: {err}")
        return None
    finally:
        _bridge_pending.pop(req_id, None)


def _sync_bridge_rpc(method: str, params: Dict[str, Any], timeout: float = 15.0) -> Any:
    if _bridge_ws is None or _server_loop is None or _server_loop.is_closed():
        return None
    future = asyncio.run_coroutine_threadsafe(_bridge_rpc(method, params, timeout=timeout), _server_loop)
    try:
        return future.result(timeout=timeout + 1.0)
    except Exception:
        return None


def _remote_action(action_type: str, target: str, extra: str = "") -> Optional[str]:
    if _bridge_ws is None:
        return None
    res = _sync_bridge_rpc("execute_action", {"action_type": action_type, "target": target, "extra": extra})
    if isinstance(res, dict):
        return res.get("result")
    return None


def _remote_command(command: str, context: str = "") -> Optional[str]:
    if _bridge_ws is None:
        return None
    res = _sync_bridge_rpc("execute_command", {"command": command, "context": context})
    if isinstance(res, dict):
        return res.get("result")
    return None


def _remote_capture_screen():
    if _bridge_ws is None:
        return None
    res = _sync_bridge_rpc("capture_screen", {}, timeout=12.0)
    if isinstance(res, dict) and res.get("image_b64"):
        try:
            raw = base64.b64decode(res["image_b64"])
            return (
                raw,
                res.get("image_mime", "image/jpeg"),
                int(res.get("width", 1920)),
                int(res.get("height", 1080)),
            )
        except Exception:
            return None
    return None


def _remote_screen_context() -> str:
    if _bridge_ws is None:
        return ""
    res = _sync_bridge_rpc("get_context", {}, timeout=6.0)
    if isinstance(res, dict) and res.get("context"):
        return str(res["context"])
    return _bridge_latest_context


def _clean_text_for_speech(text: str) -> str:
    cleaned = re.sub(r"```[\s\S]*?```", " Code block generated and ready in chat. ", text or "")
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:1200]


VOICE_PRESETS: Dict[str, Dict[str, str]] = {
    "core": {
        "voice": "en-US-ChristopherNeural",
        "pitch": "-20Hz",
        "rate": "-14%",
    },
    "brian": {
        "voice": "en-US-BrianMultilingualNeural",
        "pitch": "-16Hz",
        "rate": "-10%",
    },
    "ryan": {
        "voice": "en-GB-RyanNeural",
        "pitch": "-18Hz",
        "rate": "-12%",
    },
    "eric": {
        "voice": "en-US-EricNeural",
        "pitch": "-22Hz",
        "rate": "-12%",
    },
    "guy": {
        "voice": "en-US-GuyNeural",
        "pitch": "-18Hz",
        "rate": "-10%",
    },
}


async def synthesize_cloud_tts_b64(text: str, voice_profile: str = "core") -> Optional[str]:
    if not EDGE_TTS_AVAILABLE or not text:
        return None
    spoken = _clean_text_for_speech(text)
    if not spoken:
        return None
    profile_key = (voice_profile or "core").strip().lower()
    preset = VOICE_PRESETS.get(profile_key, VOICE_PRESETS["core"])
    voice = os.getenv("ULTRON_EDGE_VOICE", preset["voice"])
    pitch = os.getenv("ULTRON_EDGE_PITCH", preset["pitch"])
    rate = os.getenv("ULTRON_EDGE_RATE", preset["rate"])
    if profile_key in VOICE_PRESETS and profile_key != "core":
        voice = preset["voice"]
        pitch = preset["pitch"]
        rate = preset["rate"]
    try:
        comm = edge_tts.Communicate(spoken, voice=voice, pitch=pitch, rate=rate)
        buf = io.BytesIO()
        async for chunk in comm.stream():
            if chunk.get("type") == "audio":
                buf.write(chunk["data"])
        audio_bytes = buf.getvalue()
        if not audio_bytes:
            return None
        return base64.b64encode(audio_bytes).decode("ascii")
    except Exception as err:
        print(f"[CloudTTS] Edge-TTS failed: {err}")
        return None


_NOISE_HALLUCINATIONS = {
    "",
    ".",
    "..",
    "...",
    "thank you",
    "thank you.",
    "thanks",
    "thanks.",
    "thank you for watching",
    "thank you for watching.",
    "thanks for watching",
    "thanks for watching.",
    "you",
    "you.",
    "bye",
    "bye.",
    "goodbye",
    "goodbye.",
    "silence",
    "[silence]",
    "no speech",
    "mbc",
    "amara.org",
    "subtitles by",
}


def _is_noise_hallucination(text: str) -> bool:
    cleaned = re.sub(r"\s+", " ", (text or "").strip().lower())
    cleaned_no_punct = re.sub(r"[.!?,;:\"'()\[\]-]+", "", cleaned).strip()
    if not cleaned_no_punct:
        return True
    if cleaned in _NOISE_HALLUCINATIONS or cleaned_no_punct in _NOISE_HALLUCINATIONS:
        return True
    if "thank you for watching" in cleaned or "subtitles by" in cleaned:
        return True
    return False


def _transcribe_audio_bytes(
    audio_bytes: bytes,
    filename: str = "voice.webm",
    content_type: str = "audio/webm",
    language: str = "en",
) -> str:
    if not audio_bytes:
        return ""
    mime = (content_type or "audio/webm").split(";", 1)[0].strip() or "audio/webm"

    def _try_gemini_stt() -> str:
        if not (brain.gemini_client and genai_types is not None):
            return ""
        try:
            model = os.getenv("ULTRON_GEMINI_STT_MODEL", "gemini-2.5-flash")
            stt_prompt = (
                "Listen to this audio clip of a user speaking English (Indian accent) to an AI assistant named ULTRON. "
                "If the clip contains ONLY silence, laptop fan noise, music, clicks, or unintelligible background sound with NO clear spoken command, return EXACTLY: [SILENCE]. "
                "Otherwise transcribe the spoken command verbatim. Preserve Indian names, technical terms, and app names. "
                "Return ONLY the transcript or [SILENCE], nothing else."
            )
            resp = brain.gemini_client.models.generate_content(
                model=model,
                contents=[
                    genai_types.Part.from_bytes(data=audio_bytes, mime_type=mime),
                    stt_prompt,
                ],
            )
            raw = (resp.text or "").strip()
            return "" if _is_noise_hallucination(raw) else raw
        except Exception as err:
            print(f"[CloudSTT] Gemini STT failed: {err}")
            return ""

    def _try_groq_stt() -> str:
        if not brain.groq_client:
            return ""
        try:
            model = os.getenv("ULTRON_GROQ_STT_MODEL", "whisper-large-v3-turbo")
            transcript = brain.groq_client.audio.transcriptions.create(
                file=(filename or "voice.webm", audio_bytes),
                model=model,
                language="en",
                prompt="Hey Ultron, open Chrome, close that tab, take a screenshot, check Gmail, system status, weather, remind me.",
            )
            raw = (getattr(transcript, "text", "") or "").strip()
            return "" if _is_noise_hallucination(raw) else raw
        except Exception as err:
            print(f"[CloudSTT] Groq Whisper failed: {err}")
            return ""

    # Prioritize Gemini for English speech understanding; fall back to Groq Whisper if needed.
    for fn in (_try_gemini_stt, _try_groq_stt):
        text = fn()
        if text:
            return text
    return ""


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _server_loop
    prev_cloud_mode = os.environ.get("ULTRON_CLOUD_MODE")
    os.environ["ULTRON_CLOUD_MODE"] = "1"
    _server_loop = asyncio.get_running_loop()
    actions.set_remote_action_handler(_remote_action)
    tool_registry.set_remote_command_handler(_remote_command)
    screen_vision.set_remote_screen_provider(
        capture_fn=_remote_capture_screen,
        context_fn=_remote_screen_context,
    )
    telegram_bot.start_telegram_bot_if_configured()
    try:
        yield
    finally:
        telegram_bot.stop_telegram_bot()
        actions.set_remote_action_handler(None)
        tool_registry.set_remote_command_handler(None)
        screen_vision.set_remote_screen_provider(None, None)
        if prev_cloud_mode is None:
            os.environ.pop("ULTRON_CLOUD_MODE", None)
        else:
            os.environ["ULTRON_CLOUD_MODE"] = prev_cloud_mode


app = FastAPI(title="ULTRON Cloud Neural Core", lifespan=lifespan)


class LoginRequest(BaseModel):
    password: str


class ChatRequest(BaseModel):
    message: str
    provider: str = "auto"
    image_b64: Optional[str] = None
    image_mime: str = "image/jpeg"
    speak: bool = True
    voice_profile: str = "core"
    session_id: str = "default"


class TtsRequest(BaseModel):
    text: str
    voice_profile: str = "core"


class WatchRequest(BaseModel):
    enabled: bool


@app.get("/", response_class=HTMLResponse)
async def serve_hud():
    if not _CLOUD_HTML_PATH.exists():
        raise HTTPException(status_code=404, detail="cloud_ui.html missing")
    return HTMLResponse(_CLOUD_HTML_PATH.read_text(encoding="utf-8"))


_ALLOWED_ASSETS = {"ultron_theme.jpg", "ultron_theme2.jpg"}


@app.get("/assets/{filename}")
async def serve_asset(filename: str):
    if filename not in _ALLOWED_ASSETS:
        raise HTTPException(status_code=404, detail="Asset not found")
    path = _BASE_DIR / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Asset file missing")
    return FileResponse(path)


def _detect_hud_mode(message: str, reply: str, has_image: bool = False) -> str:
    combined = f"{message or ''} {reply or ''}".lower()
    if has_image or any(k in combined for k in ("screen", "window", "camera", "vision", "screenshot")):
        return "VISION"
    if "```" in (reply or "") or any(k in (message or "").lower() for k in ("code", "python", "javascript", "react", "bug", "debug", "html", "css", "sql", "script")):
        return "CODE"
    if any(k in (message or "").lower() for k in ("search", "google", "latest", "news", "lookup", "find")):
        return "SEARCH"
    if any(k in (message or "").lower() for k in ("email", "gmail", "inbox", "mail")):
        return "EMAIL"
    if any(k in (message or "").lower() for k in ("lock", "security", "status", "cpu", "ram", "sentry", "system")):
        return "SENTRY"
    return "CORE"


class MemoryRequest(BaseModel):
    content: str
    category: str = "general"


@app.get("/health")
async def health(authorization: Optional[str] = Header(default=None)):
    return {
        "status": "online",
        "cloud_mode": True,
        "auth_required": bool(_cloud_password()),
        "authenticated": _is_token_valid(authorization),
        "bridge_connected": _bridge_ws is not None,
        "watch_enabled": screen_vision.screen_observer.watch_enabled,
        "groq_ready": brain.groq_client is not None,
        "gemini_ready": brain.gemini_client is not None,
        "memory_count": cerebro.count(),
        "bridge_context": _bridge_latest_context[:400] if _bridge_latest_context else "",
    }


@app.get("/api/memory")
async def list_memory(q: Optional[str] = None, _: None = Depends(require_auth)):
    if q and q.strip():
        return {"items": cerebro.recall(q.strip(), top_k=20), "count": cerebro.count()}
    return {"items": cerebro.list_all(limit=100), "count": cerebro.count()}


@app.get("/api/history")
async def get_chat_history(
    session_id: str = "default",
    limit: int = 60,
    _: None = Depends(require_auth),
):
    items = cerebro.get_chat_history(session_id=session_id or "default", limit=limit)
    return {"session_id": session_id or "default", "items": items, "count": len(items)}


@app.get("/api/sessions")
async def list_chat_sessions(limit: int = 40, _: None = Depends(require_auth)):
    sessions = cerebro.list_chat_sessions(limit=limit)
    return {"sessions": sessions, "count": len(sessions)}


@app.delete("/api/history/{session_id}")
async def delete_chat_session(session_id: str, _: None = Depends(require_auth)):
    deleted = cerebro.clear_chat_history(session_id=session_id)
    return {"deleted": deleted}


@app.post("/api/history/clear")
async def clear_chat_history(session_id: str = "default", _: None = Depends(require_auth)):
    from conversation import conversation_manager
    conversation_manager.clear()
    cerebro.clear_chat_history(session_id=session_id or "default")
    return {"cleared": True}


@app.post("/api/memory")
async def add_memory(payload: MemoryRequest, _: None = Depends(require_auth)):
    try:
        item = cerebro.add(payload.content, payload.category)
        return {"item": item, "count": cerebro.count()}
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.delete("/api/memory/{memory_id}")
async def delete_memory(memory_id: int, _: None = Depends(require_auth)):
    deleted = cerebro.delete(memory_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Memory node not found.")
    return {"deleted": True, "count": cerebro.count()}


class ReminderRequest(BaseModel):
    text: str
    minutes: float = 15.0


class SwarmRequest(BaseModel):
    topic: str
    provider: str = "auto"


class AuditRequest(BaseModel):
    url: str


class ScribeRequest(BaseModel):
    notes: str
    provider: str = "auto"


class MacroRequest(BaseModel):
    name: str
    steps: list[str]
    description: str = ""


@app.get("/api/briefing")
async def get_briefing(city: Optional[str] = None, _: None = Depends(require_auth)):
    insights = ultron_suite.get_proactive_insights(_bridge_latest_context)
    weather = await run_in_threadpool(ultron_suite.get_weather, city or "")
    git_info = await run_in_threadpool(ultron_suite.get_git_sentinel, "")
    return {
        "chronos": insights,
        "weather": weather,
        "git": git_info,
        "reminders": ultron_suite.list_reminders(),
        "macros": ultron_suite.list_macros(),
        "memory_count": cerebro.count(),
    }


@app.get("/api/weather")
async def get_weather(city: Optional[str] = None, _: None = Depends(require_auth)):
    return await run_in_threadpool(ultron_suite.get_weather, city or "")


@app.get("/api/git-sentinel")
async def git_sentinel(repo: Optional[str] = None, _: None = Depends(require_auth)):
    return await run_in_threadpool(ultron_suite.get_git_sentinel, repo or "")


@app.get("/api/reminders")
async def list_reminders(_: None = Depends(require_auth)):
    return {"items": ultron_suite.list_reminders()}


@app.post("/api/reminders")
async def add_reminder(payload: ReminderRequest, _: None = Depends(require_auth)):
    try:
        item = ultron_suite.add_reminder(payload.text, payload.minutes)
        return {"item": item, "items": ultron_suite.list_reminders()}
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.delete("/api/reminders/{reminder_id}")
async def delete_reminder(reminder_id: int, _: None = Depends(require_auth)):
    ok = ultron_suite.complete_reminder(reminder_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Reminder not found.")
    return {"deleted": True, "items": ultron_suite.list_reminders()}


@app.post("/api/swarm")
async def run_swarm(payload: SwarmRequest, _: None = Depends(require_auth)):
    try:
        return await run_in_threadpool(ultron_suite.run_drone_swarm, payload.topic, payload.provider)
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.post("/api/watchtower")
async def run_watchtower(payload: AuditRequest, _: None = Depends(require_auth)):
    try:
        return await run_in_threadpool(ultron_suite.audit_url, payload.url)
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.post("/api/scribe")
async def run_scribe(payload: ScribeRequest, _: None = Depends(require_auth)):
    try:
        summary = await run_in_threadpool(ultron_suite.summarize_notes, payload.notes, payload.provider)
        return {"summary": summary}
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.get("/api/macros")
async def list_macros(_: None = Depends(require_auth)):
    return {"items": ultron_suite.list_macros()}


@app.post("/api/macros")
async def save_macro(payload: MacroRequest, _: None = Depends(require_auth)):
    try:
        item = ultron_suite.save_macro(payload.name, payload.steps, payload.description)
        return {"item": item, "items": ultron_suite.list_macros()}
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.post("/api/macros/{name}/run")
async def run_macro(name: str, _: None = Depends(require_auth)):
    res = await run_in_threadpool(ultron_suite.handle_command, f"run macro {name}")
    if res is None:
        raise HTTPException(status_code=404, detail="Macro not found.")
    return {"result": res}


@app.post("/api/login")
async def login(payload: LoginRequest):
    pw = _cloud_password()
    if not pw:
        return {"token": ""}
    if not hmac.compare_digest(payload.password or "", pw):
        raise HTTPException(status_code=401, detail="Invalid access password.")
    return {"token": _make_session_token(pw)}


@app.post("/api/watch")
async def toggle_watch(payload: WatchRequest, _: None = Depends(require_auth)):
    enabled = screen_vision.screen_observer.set_watch_mode(payload.enabled)
    return {"watch_enabled": enabled}


@app.post("/api/tts")
async def tts_endpoint(payload: TtsRequest, _: None = Depends(require_auth)):
    audio_b64 = await synthesize_cloud_tts_b64(payload.text, payload.voice_profile)
    return {"audio_b64": audio_b64, "audio_mime": "audio/mpeg"}


@app.post("/api/chat")
async def chat_endpoint(payload: ChatRequest, _: None = Depends(require_auth)):
    msg = (payload.message or "").strip()
    if not msg:
        raise HTTPException(status_code=400, detail="Message cannot be empty.")

    img_bytes = None
    if payload.image_b64:
        try:
            raw_b64 = payload.image_b64.split(",", 1)[-1]
            img_bytes = base64.b64decode(raw_b64)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid base64 image payload.")

    sid = (payload.session_id or "default").strip() or "default"
    if sid != "default":
        cerebro.append_chat_message("user", msg, session_id=sid)

    reply = await run_in_threadpool(
        assistant.process_message,
        msg,
        payload.provider,
        img_bytes,
        payload.image_mime or "image/jpeg",
    )

    hud_mode = _detect_hud_mode(msg, reply, has_image=bool(img_bytes))
    if sid != "default":
        cerebro.append_chat_message("assistant", reply, session_id=sid, hud_mode=hud_mode)

    if re.match(r"^(?:please\s+)?(?:remember(?:\s+that)?|don't\s+forget(?:\s+that)?)\s+", msg, re.I):
        fact = re.sub(r"^(?:please\s+)?(?:remember(?:\s+that)?|don't\s+forget(?:\s+that)?)\s+", "", msg, flags=re.I).strip().rstrip(".!?")
        if fact:
            try:
                cerebro.add(fact, category="user")
            except Exception:
                pass

    audio_b64 = (
        await synthesize_cloud_tts_b64(reply, payload.voice_profile)
        if payload.speak
        else None
    )
    return {
        "reply": reply,
        "hud_mode": hud_mode,
        "session_id": sid,
        "memory_count": cerebro.count(),
        "audio_b64": audio_b64,
        "audio_mime": "audio/mpeg",
        "bridge_connected": _bridge_ws is not None,
        "watch_enabled": screen_vision.screen_observer.watch_enabled,
    }


@app.post("/api/voice")
async def voice_endpoint(
    audio: UploadFile = File(...),
    provider: str = Form("auto"),
    speak: str = Form("true"),
    voice_profile: str = Form("core"),
    language: str = Form("auto"),
    session_id: str = Form("default"),
    image_b64: Optional[str] = Form(default=None),
    _: None = Depends(require_auth),
):
    audio_bytes = await audio.read()
    transcript = await run_in_threadpool(
        _transcribe_audio_bytes,
        audio_bytes,
        audio.filename or "voice.webm",
        audio.content_type or "audio/webm",
        language,
    )
    if not transcript:
        return {
            "transcript": "",
            "reply": "",
            "hud_mode": "CORE",
            "audio_b64": None,
            "audio_mime": "audio/mpeg",
        }

    img_bytes = None
    if image_b64:
        try:
            img_bytes = base64.b64decode(image_b64.split(",", 1)[-1])
        except Exception:
            img_bytes = None

    sid = (session_id or "default").strip() or "default"
    if sid != "default":
        cerebro.append_chat_message("user", transcript, session_id=sid)

    reply = await run_in_threadpool(
        assistant.process_message,
        transcript,
        provider,
        img_bytes,
        "image/jpeg",
    )
    hud_mode = _detect_hud_mode(transcript, reply, has_image=bool(img_bytes))
    if sid != "default":
        cerebro.append_chat_message("assistant", reply, session_id=sid, hud_mode=hud_mode)

    want_speak = speak.strip().lower() not in ("0", "false", "no", "off")
    audio_b64 = (
        await synthesize_cloud_tts_b64(reply, voice_profile)
        if want_speak
        else None
    )
    return {
        "transcript": transcript,
        "reply": reply,
        "hud_mode": hud_mode,
        "session_id": sid,
        "memory_count": cerebro.count(),
        "audio_b64": audio_b64,
        "audio_mime": "audio/mpeg",
        "bridge_connected": _bridge_ws is not None,
        "watch_enabled": screen_vision.screen_observer.watch_enabled,
    }


@app.websocket("/ws/bridge")
async def bridge_websocket(websocket: WebSocket):
    global _bridge_ws, _bridge_latest_context
    expected = _bridge_token()
    supplied = websocket.headers.get("x-bridge-token") or websocket.query_params.get("token") or ""
    if expected and not hmac.compare_digest(supplied, expected):
        await websocket.close(code=4001)
        return

    await websocket.accept()
    _bridge_ws = websocket
    print("[CloudBridge] Laptop bridge connected.")
    try:
        while True:
            raw = await websocket.receive_text()
            data = json.loads(raw)
            msg_type = data.get("type")
            if msg_type == "rpc_result":
                req_id = data.get("id")
                fut = _bridge_pending.get(req_id)
                if fut and not fut.done():
                    fut.set_result(data.get("payload"))
            elif msg_type == "heartbeat":
                if data.get("context"):
                    _bridge_latest_context = str(data["context"])
    except WebSocketDisconnect:
        print("[CloudBridge] Laptop bridge disconnected.")
    except Exception as err:
        print(f"[CloudBridge] WebSocket error: {err}")
    finally:
        if _bridge_ws is websocket:
            _bridge_ws = None


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "7860"))
    uvicorn.run("cloud_server:app", host="0.0.0.0", port=port, reload=False)
