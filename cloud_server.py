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
import zipfile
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
from fastapi.responses import FileResponse, HTMLResponse, Response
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
_bridge_device_info: Dict[str, Any] = {}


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


def _remote_inbox(op: str, params: Dict[str, Any]) -> Optional[str]:
    if _bridge_ws is None:
        return None
    payload = dict(params or {})
    payload["op"] = op
    res = _sync_bridge_rpc("inbox_op", payload, timeout=25.0)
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
    cleaned = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1", cleaned)
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", cleaned)
    cleaned = re.sub(r"[*_~]{1,3}", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:5000]


def _split_speech_chunks(text: str, max_chars: int = 1000) -> list[str]:
    """Split cleaned speech text into sentence-bounded chunks for reliable Edge-TTS synthesis."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if s.strip()]
    chunks: list[str] = []
    current = ""

    def _flush_long_segment(seg: str) -> None:
        nonlocal current
        words = seg.split()
        for word in words:
            if not current:
                current = word
            elif len(current) + 1 + len(word) <= max_chars:
                current = f"{current} {word}"
            else:
                chunks.append(current)
                current = word

    for sentence in sentences:
        if len(sentence) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            for clause in re.split(r"(?<=[,;:])\s+", sentence):
                clause = clause.strip()
                if not clause:
                    continue
                if len(clause) > max_chars:
                    _flush_long_segment(clause)
                elif not current:
                    current = clause
                elif len(current) + 1 + len(clause) <= max_chars:
                    current = f"{current} {clause}"
                else:
                    chunks.append(current)
                    current = clause
        elif not current:
            current = sentence
        elif len(current) + 1 + len(sentence) <= max_chars:
            current = f"{current} {sentence}"
        else:
            chunks.append(current)
            current = sentence

    if current:
        chunks.append(current)
    return chunks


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
    chunks = _split_speech_chunks(spoken, max_chars=1000)
    if not chunks:
        return None
    async def _synth_chunk(chunk_text: str) -> bytes:
        try:
            async def _stream() -> bytes:
                out = io.BytesIO()
                comm = edge_tts.Communicate(chunk_text, voice=voice, pitch=pitch, rate=rate)
                async for chunk in comm.stream():
                    if chunk.get("type") == "audio":
                        out.write(chunk["data"])
                return out.getvalue()
            return await asyncio.wait_for(_stream(), timeout=12.0)
        except Exception as chunk_err:
            print(f"[CloudTTS] Edge-TTS chunk failed: {chunk_err}")
            return b""

    try:
        parts = await asyncio.gather(*(_synth_chunk(c) for c in chunks))
        audio_bytes = b"".join(parts)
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


_AUDIO_EXT_MIME = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".flac": "audio/flac",
    ".webm": "audio/webm",
}


def _infer_audio_mime(filename: str, content_type: str) -> str:
    raw_mime = (content_type or "").split(";", 1)[0].strip().lower()
    if raw_mime and raw_mime != "application/octet-stream":
        return raw_mime
    ext = Path(filename or "").suffix.lower()
    return _AUDIO_EXT_MIME.get(ext, "audio/webm")


def _transcribe_audio_bytes(
    audio_bytes: bytes,
    filename: str = "voice.webm",
    content_type: str = "audio/webm",
    language: str = "en",
) -> str:
    if not audio_bytes:
        return ""
    mime = _infer_audio_mime(filename, content_type)
    lang_code = (language or "").strip().lower()
    if lang_code in ("", "auto", "default"):
        lang_code = ""

    def _try_gemini_stt() -> str:
        if not (brain.gemini_client and genai_types is not None):
            return ""
        for model in (
            os.getenv("ULTRON_GEMINI_STT_MODEL", "").strip() or "gemini-flash-latest",
            "gemini-flash-lite-latest",
        ):
            try:
                stt_prompt = (
                    "Listen carefully to the entire audio clip from start to finish. A user with an Indian English accent is speaking to an AI assistant named ULTRON. "
                    "Transcribe EVERY spoken word and complete sentence verbatim—never truncate, summarize, or drop words. "
                    "Preserve Indian names (Murasoli, Kongu, Tiruvannamalai), pop-culture names, technical terms, and commands accurately. "
                    "Only if there is NO human speech at all (pure silence, fan noise, clicks, or music), return EXACTLY: [SILENCE]. "
                    "Return ONLY the verbatim transcript or [SILENCE]."
                )
                resp = brain.gemini_client.models.generate_content(
                    model=model,
                    contents=[
                        genai_types.Part.from_bytes(data=audio_bytes, mime_type=mime),
                        stt_prompt,
                    ],
                )
                raw = (getattr(resp, "text", "") or "").strip()
                if raw and not _is_noise_hallucination(raw):
                    return raw
            except Exception as err:
                print(f"[CloudSTT] Gemini STT ({model}) failed: {err}")
        return ""

    def _try_groq_whisper(model: str) -> str:
        if not brain.groq_client:
            return ""
        try:
            kwargs: Dict[str, Any] = {
                "file": (filename or "voice.webm", audio_bytes, mime),
                "model": model,
                "temperature": 0.0,
                "prompt": (
                    "Ultron, Oracle, Cerebro, Murasoli Balaji, Kongu Engineering College, "
                    "Python, VS Code, Chrome, YouTube, Study Lab, Captain America, Peggy Carter, "
                    "open, close, search, tell me about, research, summarize."
                ),
            }
            if lang_code:
                kwargs["language"] = lang_code
            transcript = brain.groq_client.audio.transcriptions.create(**kwargs)
            raw = (getattr(transcript, "text", "") or "").strip()
            return "" if _is_noise_hallucination(raw) else raw
        except Exception as err:
            print(f"[CloudSTT] Groq Whisper ({model}) failed: {err}")
            return ""

    # Prioritize Groq whisper-large-v3 (highest accuracy on Indian English accents & zero 404 latency),
    # then whisper-large-v3-turbo, then Gemini multimodal STT.
    for fn in (
        lambda: _try_groq_whisper(os.getenv("ULTRON_GROQ_STT_MODEL", "whisper-large-v3")),
        lambda: _try_groq_whisper("whisper-large-v3-turbo"),
        _try_gemini_stt,
    ):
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
    import inbox
    actions.set_remote_action_handler(_remote_action)
    tool_registry.set_remote_command_handler(_remote_command)
    inbox.set_remote_inbox_handler(_remote_inbox)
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
        inbox.set_remote_inbox_handler(None)
        screen_vision.set_remote_screen_provider(None, None)
        if prev_cloud_mode is None:
            os.environ.pop("ULTRON_CLOUD_MODE", None)
        else:
            os.environ["ULTRON_CLOUD_MODE"] = prev_cloud_mode


app = FastAPI(title="ULTRON Cloud Neural Core", lifespan=lifespan)

from ide_server import router as ide_router
app.include_router(ide_router, dependencies=[Depends(require_auth)])

from oracle_engine import oracle_router
app.include_router(oracle_router, dependencies=[Depends(require_auth)])

from study_engine import study_router
app.include_router(study_router, dependencies=[Depends(require_auth)])

from autonomy_engine import autonomy_router, configure_autonomy_bridge
app.include_router(autonomy_router, dependencies=[Depends(require_auth)])

configure_autonomy_bridge(
    rpc_fn=_sync_bridge_rpc,
    info_fn=lambda: {
        "connected": _bridge_ws is not None,
        "device_name": _bridge_device_info.get("device_name", ""),
        "platform": _bridge_device_info.get("platform", ""),
        "capabilities": _bridge_device_info.get("capabilities", []),
        "active_window": (_bridge_latest_context.splitlines()[1] if len(_bridge_latest_context.splitlines()) > 1 else ""),
    },
)


class LoginRequest(BaseModel):
    password: str


class ChatRequest(BaseModel):
    message: str
    provider: str = "auto"
    nvidia_model: Optional[str] = None
    image_b64: Optional[str] = None
    image_mime: str = "image/jpeg"
    speak: bool = True
    voice_profile: str = "core"
    session_id: str = "default"
    private_mode: bool = False


class TtsRequest(BaseModel):
    text: str
    voice_profile: str = "core"


class WatchRequest(BaseModel):
    enabled: bool


class ImageGenerateRequest(BaseModel):
    prompt: str
    provider: str = "auto"
    width: int = 1024
    height: int = 1024


class AudioGenerateRequest(BaseModel):
    text: str
    voice_profile: str = "core"
    filename: Optional[str] = None


class ZipExportFile(BaseModel):
    path: str
    content: str


class ZipExportRequest(BaseModel):
    project_name: str = "ultron-project"
    files: list[ZipExportFile]


ZipExportRequest.model_rebuild()


@app.get("/", response_class=HTMLResponse)
async def serve_hud():
    if not _CLOUD_HTML_PATH.exists():
        raise HTTPException(status_code=404, detail="cloud_ui.html missing")
    return HTMLResponse(_CLOUD_HTML_PATH.read_text(encoding="utf-8"))


@app.get("/code", response_class=HTMLResponse)
async def serve_code_studio():
    code_path = _CLOUD_HTML_PATH.parent / "cloud_code.html"
    if not code_path.exists():
        raise HTTPException(status_code=404, detail="cloud_code.html missing")
    return HTMLResponse(code_path.read_text(encoding="utf-8"))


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
    if any(k in (message or "").lower() for k in ("email", "gmail", "inbox", "indox", "mail")):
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
        "groq_ready": brain.groq_client is not None or bool(brain._get_provider_keys("groq")),
        "gemini_ready": brain.gemini_client is not None or bool(brain._get_provider_keys("gemini")),
        "nvidia_ready": bool(brain._get_provider_keys("nvidia")),
        "ollama_ready": brain._provider_available("ollama"),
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
    try:
        insights = ultron_suite.get_proactive_insights(_bridge_latest_context)
    except Exception as err:
        insights = {"phase": "Standby", "workflow": "STANDBY", "uptime_minutes": 0, "active_reminders": 0, "overdue_reminders": 0, "suggestions": [], "error": str(err)}

    weather_res, git_res = await asyncio.gather(
        run_in_threadpool(ultron_suite.get_weather, city or ""),
        run_in_threadpool(ultron_suite.get_git_sentinel, ""),
        return_exceptions=True,
    )
    if isinstance(weather_res, Exception):
        weather_res = {"ok": False, "location": city or "", "error": str(weather_res)}
    if isinstance(git_res, Exception):
        git_res = {"ok": False, "repo": "", "error": str(git_res)}

    try:
        reminders = ultron_suite.list_reminders()
    except Exception:
        reminders = []
    try:
        macros = ultron_suite.list_macros()
    except Exception:
        macros = []
    try:
        mem_count = cerebro.count()
    except Exception:
        mem_count = 0

    return {
        "chronos": insights,
        "weather": weather_res,
        "git": git_res,
        "reminders": reminders,
        "macros": macros,
        "memory_count": mem_count,
    }


@app.get("/api/weather")
async def get_weather(city: Optional[str] = None, _: None = Depends(require_auth)):
    try:
        return await run_in_threadpool(ultron_suite.get_weather, city or "")
    except Exception as err:
        return {"ok": False, "location": city or "", "error": f"{type(err).__name__}: {err}"}


@app.get("/api/git-sentinel")
async def git_sentinel(repo: Optional[str] = None, _: None = Depends(require_auth)):
    try:
        return await run_in_threadpool(ultron_suite.get_git_sentinel, repo or "")
    except Exception as err:
        return {"ok": False, "repo": repo or "", "error": f"{type(err).__name__}: {err}"}


@app.get("/api/reminders")
async def list_reminders(_: None = Depends(require_auth)):
    try:
        return {"items": ultron_suite.list_reminders()}
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"Failed to list reminders: {err}")


@app.post("/api/reminders")
async def add_reminder(payload: ReminderRequest, _: None = Depends(require_auth)):
    try:
        item = ultron_suite.add_reminder(payload.text, payload.minutes)
        return {"item": item, "items": ultron_suite.list_reminders()}
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"Failed to add reminder: {err}")


@app.delete("/api/reminders/{reminder_id}")
async def delete_reminder(reminder_id: int, _: None = Depends(require_auth)):
    try:
        ok = ultron_suite.complete_reminder(reminder_id)
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"Failed to delete reminder: {err}")
    if not ok:
        raise HTTPException(status_code=404, detail="Reminder not found.")
    return {"deleted": True, "items": ultron_suite.list_reminders()}


@app.post("/api/swarm")
async def run_swarm(payload: SwarmRequest, _: None = Depends(require_auth)):
    try:
        return await run_in_threadpool(ultron_suite.run_drone_swarm, payload.topic, payload.provider)
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"Drone swarm failed: {err}")


@app.post("/api/watchtower")
async def run_watchtower(payload: AuditRequest, _: None = Depends(require_auth)):
    try:
        return await run_in_threadpool(ultron_suite.audit_url, payload.url)
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"Watchtower audit failed: {err}")


@app.post("/api/scribe")
async def run_scribe(payload: ScribeRequest, _: None = Depends(require_auth)):
    try:
        summary = await run_in_threadpool(ultron_suite.summarize_notes, payload.notes, payload.provider)
        return {"summary": summary}
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"Meeting Scribe failed: {err}")


@app.get("/api/macros")
async def list_macros(_: None = Depends(require_auth)):
    try:
        return {"items": ultron_suite.list_macros()}
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"Failed to list macros: {err}")


@app.post("/api/macros")
async def save_macro(payload: MacroRequest, _: None = Depends(require_auth)):
    try:
        item = ultron_suite.save_macro(payload.name, payload.steps, payload.description)
        return {"item": item, "items": ultron_suite.list_macros()}
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"Failed to save macro: {err}")


@app.post("/api/macros/{name}/run")
async def run_macro(name: str, _: None = Depends(require_auth)):
    mac = ultron_suite.get_macro(name)
    if not mac:
        raise HTTPException(status_code=404, detail="Macro not found.")
    try:
        res = await run_in_threadpool(ultron_suite.handle_command, f"run macro {mac['name']}")
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"Macro execution failed: {err}")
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


class GmailSwitchRequest(BaseModel):
    account: Optional[str] = None


class GmailInboxRequest(BaseModel):
    hours: int = 24
    limit: int = 12


class GmailReadRequest(BaseModel):
    target: str


class GmailDraftRequest(BaseModel):
    target: str
    instruction: str = ""
    provider: str = "auto"


class GmailSendDraftRequest(BaseModel):
    to: Optional[str] = None
    subject: Optional[str] = None
    body: Optional[str] = None


@app.get("/api/gmail/accounts")
async def gmail_accounts_endpoint(_: None = Depends(require_auth)):
    import inbox
    return await run_in_threadpool(inbox.get_gmail_accounts_status)


@app.post("/api/gmail/switch")
async def gmail_switch_endpoint(payload: GmailSwitchRequest, _: None = Depends(require_auth)):
    import inbox
    def _do_switch():
        target = (payload.account or "").strip().lower()
        if target in ("1", "2", "primary", "secondary", "alt", "work"):
            inbox.set_active_account(target)
        else:
            inbox.switch_active_account()
        if _bridge_ws is not None:
            _remote_inbox("switch", {"target": inbox.get_active_account_name()})
        return inbox.get_gmail_accounts_status()
    return await run_in_threadpool(_do_switch)


@app.post("/api/gmail/inbox")
async def gmail_inbox_endpoint(payload: GmailInboxRequest, _: None = Depends(require_auth)):
    import inbox
    hours = max(1, min(int(payload.hours or 24), 720))
    limit = max(1, min(int(payload.limit or 12), 25))
    return await run_in_threadpool(inbox.get_prioritized_inbox_data, hours, limit)


@app.post("/api/gmail/read")
async def gmail_read_endpoint(payload: GmailReadRequest, _: None = Depends(require_auth)):
    import inbox
    return await run_in_threadpool(inbox.get_email_item, payload.target)


@app.post("/api/gmail/draft")
async def gmail_draft_endpoint(payload: GmailDraftRequest, _: None = Depends(require_auth)):
    import inbox
    return await run_in_threadpool(inbox.create_reply_draft, payload.target, payload.instruction or "", payload.provider or "auto")


@app.post("/api/gmail/send")
async def gmail_send_draft_endpoint(payload: GmailSendDraftRequest, _: None = Depends(require_auth)):
    import inbox
    msg = await run_in_threadpool(inbox.send_pending_draft, payload.to, payload.subject, payload.body)
    ok = "successfully sent" in (msg or "").lower()
    return {"ok": ok, "message": msg}


@app.post("/api/gmail/cancel-draft")
async def gmail_cancel_draft_endpoint(_: None = Depends(require_auth)):
    import inbox
    inbox.clear_pending_draft()
    return {"ok": True}


@app.post("/api/tts")
async def tts_endpoint(payload: TtsRequest, _: None = Depends(require_auth)):
    audio_b64 = await synthesize_cloud_tts_b64(payload.text, payload.voice_profile)
    return {"audio_b64": audio_b64, "audio_mime": "audio/mpeg"}


@app.get("/api/image/providers")
async def image_providers_endpoint(_: None = Depends(require_auth)):
    return {
        "cloudflare": bool(os.getenv("CLOUDFLARE_ACCOUNT_ID") and os.getenv("CLOUDFLARE_API_TOKEN")),
        "nvidia": bool(os.getenv("NVIDIA_API_KEY")),
        "flux_zerogpu": True,
        "z_image_zerogpu": True,
        "flux_dev_zerogpu": True,
        "horde_key": bool(os.getenv("HORDE_API_KEY")),
        "gemini": bool(os.getenv("GEMINI_API_KEY")),
        "zerogpu_cooldown": brain._img_on_cooldown("zerogpu"),
    }


@app.post("/api/generate-image")
async def generate_image_endpoint(
    payload: ImageGenerateRequest,
    _: None = Depends(require_auth),
):
    prompt = (payload.prompt or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="Image prompt cannot be empty.")
    width = max(256, min(int(payload.width or 1024), 1536))
    height = max(256, min(int(payload.height or 1024), 1536))
    try:
        img_bytes, mime_type, used_provider = await run_in_threadpool(
            brain.generate_image,
            prompt,
            payload.provider or "auto",
            width,
            height,
        )
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"Image generation failed: {err}")
    return {
        "generated_image_b64": base64.b64encode(img_bytes).decode("ascii"),
        "generated_image_mime": mime_type,
        "provider": used_provider,
        "prompt": prompt,
    }


@app.post("/api/generate-audio")
async def generate_audio_endpoint(
    payload: AudioGenerateRequest,
    _: None = Depends(require_auth),
):
    text = (payload.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Audio text cannot be empty.")

    audio_b64 = await synthesize_cloud_tts_b64(text, payload.voice_profile)
    audio_mime = "audio/mpeg"
    if not audio_b64:
        try:
            audio_b64, audio_mime = await run_in_threadpool(
                brain.generate_audio_b64,
                text,
                payload.voice_profile,
            )
        except Exception as err:
            raise HTTPException(status_code=502, detail=f"Audio generation failed: {err}")

    ext = "wav" if "wav" in audio_mime else "mp3"
    raw_name = Path(payload.filename or f"ultron_audio.{ext}").name
    if not raw_name.lower().endswith((".mp3", ".wav")):
        raw_name = f"{raw_name}.{ext}"
    return {
        "generated_audio_b64": audio_b64,
        "generated_audio_mime": audio_mime,
        "generated_audio_filename": raw_name,
    }


@app.post("/api/export-zip")
async def export_zip_endpoint(
    payload: ZipExportRequest,
    _: None = Depends(require_auth),
):
    if not payload.files:
        raise HTTPException(status_code=400, detail="No files provided for ZIP export.")
    safe_proj = re.sub(r"[^a-zA-Z0-9_-]+", "-", (payload.project_name or "ultron-project")).strip("-") or "ultron-project"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        used_names: set[str] = set()
        for idx, item in enumerate(payload.files, 1):
            clean_name = Path((item.path or f"file_{idx}.txt").replace("\\", "/")).name
            if not clean_name or clean_name in (".", ".."):
                clean_name = f"file_{idx}.txt"
            if clean_name in used_names:
                stem = Path(clean_name).stem
                suf = Path(clean_name).suffix
                clean_name = f"{stem}_{idx}{suf}"
            used_names.add(clean_name)
            zf.writestr(clean_name, item.content or "")
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{safe_proj}.zip"'},
    )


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
    if sid != "default" and not payload.private_mode:
        cerebro.append_chat_message("user", msg, session_id=sid)

    try:
        reply = await run_in_threadpool(
            assistant.process_message,
            msg,
            payload.provider,
            img_bytes,
            payload.image_mime or "image/jpeg",
            **(
                {"nvidia_model": payload.nvidia_model}
                if payload.nvidia_model
                else {}
            ),
            **(
                {"private_mode": True}
                if payload.private_mode
                else {}
            ),
        )
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"Assistant processing failed: {err}")

    media = getattr(assistant, "consume_last_generated_media", lambda: {})() or {}
    hud_mode = _detect_hud_mode(msg, reply, has_image=bool(img_bytes))
    if sid != "default" and not payload.private_mode:
        cerebro.append_chat_message("assistant", reply, session_id=sid, hud_mode=hud_mode)

    if not payload.private_mode and re.match(r"^(?:please\s+)?(?:remember(?:\s+that)?|don't\s+forget(?:\s+that)?)\s+", msg, re.I):
        fact = re.sub(r"^(?:please\s+)?(?:remember(?:\s+that)?|don't\s+forget(?:\s+that)?)\s+", "", msg, flags=re.I).strip().rstrip(".!?")
        if fact:
            try:
                cerebro.add_memory(fact, category="semantic", source_type="explicit_remember")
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
        "private_mode": payload.private_mode,
        "memory_count": cerebro.count(),
        "memory_used_count": media.get("memory_used_count", 0),
        "memory_sources": media.get("memory_sources", []),
        "cerebro_state": media.get("cerebro_state") or ("PRIVATE MODE ACTIVE" if payload.private_mode else "CEREBRO ONLINE"),
        "pending_approvals_added": media.get("pending_approvals_added", 0),
        "audio_b64": audio_b64,
        "audio_mime": "audio/mpeg",
        "generated_image_b64": media.get("generated_image_b64"),
        "generated_image_mime": media.get("generated_image_mime"),
        "generated_audio_b64": media.get("generated_audio_b64"),
        "generated_audio_mime": media.get("generated_audio_mime"),
        "generated_audio_filename": media.get("generated_audio_filename"),
        "bridge_connected": _bridge_ws is not None,
        "watch_enabled": screen_vision.screen_observer.watch_enabled,
    }


@app.post("/api/voice")
async def voice_endpoint(
    audio: UploadFile = File(...),
    provider: str = Form("auto"),
    nvidia_model: str = Form(""),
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

    try:
        reply = await run_in_threadpool(
            assistant.process_message,
            transcript,
            provider,
            img_bytes,
            "image/jpeg",
            **(
                {"nvidia_model": nvidia_model}
                if nvidia_model
                else {}
            ),
        )
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"Assistant processing failed: {err}")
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


_TEXT_UPLOAD_EXTS = {
    ".txt", ".py", ".js", ".md", ".ts", ".tsx", ".jsx", ".json", ".csv",
    ".html", ".htm", ".css", ".yaml", ".yml", ".xml", ".sql", ".sh", ".log",
    ".ini", ".cfg", ".env", ".toml",
}
_IMAGE_UPLOAD_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
_IMAGE_EXT_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}
_MAX_UPLOAD_TEXT_CHARS = 50000


def _extract_pdf_text(raw_bytes: bytes) -> str:
    text_parts: list[str] = []
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(raw_bytes))
        for page in reader.pages:
            page_txt = page.extract_text() or ""
            if page_txt.strip():
                text_parts.append(page_txt)
        joined = "\n\n".join(text_parts).strip()
        if joined:
            return joined
    except Exception:
        pass

    try:
        import pymupdf

        with pymupdf.open(stream=raw_bytes, filetype="pdf") as doc:
            for page in doc:
                page_txt = page.get_text("text") or ""
                if page_txt.strip():
                    text_parts.append(page_txt)
        return "\n\n".join(text_parts).strip()
    except Exception as err:
        raise ValueError(f"Failed to extract text from PDF: {err}") from err


def _extract_docx_text(raw_bytes: bytes) -> str:
    try:
        import docx

        document = docx.Document(io.BytesIO(raw_bytes))
        parts = [p.text for p in document.paragraphs if p.text and p.text.strip()]
        for table in document.tables:
            for row in table.rows:
                cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
                if cells:
                    parts.append(" | ".join(cells))
        return "\n".join(parts).strip()
    except Exception as err:
        raise ValueError(f"Failed to extract text from DOCX: {err}") from err


def _extract_uploaded_document(filename: str, raw_bytes: bytes) -> str:
    ext = Path(filename or "").suffix.lower()
    if ext == ".pdf":
        return _extract_pdf_text(raw_bytes)
    if ext == ".docx":
        return _extract_docx_text(raw_bytes)
    return raw_bytes.decode("utf-8", errors="replace").strip()


@app.post("/api/upload")
async def upload_file(
    file: UploadFile = File(...),
    prompt: Optional[str] = Form(default=None),
    provider: str = Form("auto"),
    nvidia_model: str = Form(""),
    _: None = Depends(require_auth),
):
    filename = Path(file.filename or "upload.txt").name
    ext = Path(filename).suffix.lower()
    content_type = (file.content_type or "application/octet-stream").split(";", 1)[0].strip().lower()

    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    is_image = ext in _IMAGE_UPLOAD_EXTS or content_type.startswith("image/")
    is_pdf = ext == ".pdf" or content_type == "application/pdf"
    is_docx = ext == ".docx" or content_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    is_text = ext in _TEXT_UPLOAD_EXTS or content_type.startswith("text/")

    if not (is_image or is_pdf or is_docx or is_text):
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{ext or content_type}'. Supported: .pdf, .docx, .txt, .py, .js, .md, and images.",
        )

    if is_image:
        img_mime = content_type if content_type.startswith("image/") else _IMAGE_EXT_MIME.get(ext, "image/jpeg")
        img_b64 = base64.b64encode(raw_bytes).decode("ascii")
        img_prompt = (prompt or "").strip() or (
            f"Analyze this uploaded image ({filename}) and extract any visible text or key details concisely."
        )
        extracted_text = ""
        try:
            extracted_text = await run_in_threadpool(
                assistant.process_message,
                img_prompt,
                provider,
                raw_bytes,
                img_mime,
                **(
                    {"nvidia_model": nvidia_model}
                    if nvidia_model
                    else {}
                ),
            )
        except Exception as err:
            print(f"[CloudUpload] Image vision analysis failed: {err}")
        truncated = len(extracted_text) > _MAX_UPLOAD_TEXT_CHARS
        return {
            "filename": filename,
            "content_type": img_mime,
            "size": len(raw_bytes),
            "kind": "image",
            "extracted_text": extracted_text[:_MAX_UPLOAD_TEXT_CHARS],
            "truncated": truncated,
            "image_b64": img_b64,
            "image_mime": img_mime,
        }

    try:
        extracted_text = await run_in_threadpool(_extract_uploaded_document, filename, raw_bytes)
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))

    truncated = len(extracted_text) > _MAX_UPLOAD_TEXT_CHARS
    return {
        "filename": filename,
        "content_type": content_type,
        "size": len(raw_bytes),
        "kind": "document" if (is_pdf or is_docx) else "text",
        "extracted_text": extracted_text[:_MAX_UPLOAD_TEXT_CHARS],
        "truncated": truncated,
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
            elif msg_type == "hello":
                dev = data.get("device")
                if isinstance(dev, dict):
                    _bridge_device_info.clear()
                    _bridge_device_info.update(dev)
            elif msg_type == "heartbeat":
                if data.get("context"):
                    _bridge_latest_context = str(data["context"])
                dev = data.get("device")
                if isinstance(dev, dict):
                    _bridge_device_info.clear()
                    _bridge_device_info.update(dev)
    except WebSocketDisconnect:
        print("[CloudBridge] Laptop bridge disconnected.")
    except Exception as err:
        print(f"[CloudBridge] WebSocket error: {err}")
    finally:
        if _bridge_ws is websocket:
            _bridge_ws = None


# =====================================================================
# CEREBRO 2.0 — PERSONAL NEURAL INTELLIGENCE ENGINE REST API
# =====================================================================
import time as _time_mod
_CEREBRO_RATE_BUCKETS: dict[str, list[float]] = {}


def _check_cerebro_rate_limit(bucket: str = "cerebro", max_per_min: int = 120) -> None:
    now = _time_mod.time()
    hist = [t for t in _CEREBRO_RATE_BUCKETS.get(bucket, []) if now - t < 60.0]
    if len(hist) >= max_per_min:
        raise HTTPException(status_code=429, detail="Cerebro rate limit exceeded. Please wait a moment.")
    hist.append(now)
    _CEREBRO_RATE_BUCKETS[bucket] = hist


class CerebroMemoryCreate(BaseModel):
    content: str
    category: str = "semantic"
    layer: Optional[str] = None
    importance_score: float = 0.65
    confidence_score: float = 0.9
    sensitivity_level: str = "normal"
    source_type: str = "manual"
    source_reference: str = ""
    allow_local_sensitive: bool = False


class CerebroSearchRequest(BaseModel):
    query: str
    top_k: Optional[int] = None
    layer: Optional[str] = None
    include_sensitive: Optional[bool] = None


class CerebroExtractRequest(BaseModel):
    user_message: str
    assistant_reply: str = ""
    private_mode: bool = False


class CerebroApprovalAction(BaseModel):
    approval_id: int


class CerebroGraphCreate(BaseModel):
    source_entity: str
    relation: str
    target_entity: str
    category: str = "general"
    confidence_score: float = 0.9


class CerebroResetRequest(BaseModel):
    confirm: bool = False


@app.get("/api/cerebro/status")
async def cerebro_status_endpoint(_: None = Depends(require_auth)):
    _check_cerebro_rate_limit()
    stats = cerebro.get_statistics()
    return {
        "status": "CEREBRO ONLINE",
        "version": "2.0",
        "memory_enabled": os.getenv("MEMORY_ENABLED", "1") != "0",
        "backend": stats["backend"],
        "pg_error": stats.get("pg_error"),
        "statistics": stats,
    }


@app.get("/api/cerebro/statistics")
async def cerebro_statistics_endpoint(_: None = Depends(require_auth)):
    _check_cerebro_rate_limit()
    return cerebro.get_statistics()


@app.get("/api/cerebro/settings")
async def cerebro_get_settings_endpoint(_: None = Depends(require_auth)):
    return cerebro.get_settings()


@app.patch("/api/cerebro/settings")
async def cerebro_patch_settings_endpoint(payload: Dict[str, Any], _: None = Depends(require_auth)):
    try:
        return cerebro.update_settings(payload)
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.get("/api/cerebro/profile")
async def cerebro_get_profile_endpoint(_: None = Depends(require_auth)):
    return {"profile": cerebro.get_profile()}


@app.patch("/api/cerebro/profile")
async def cerebro_patch_profile_endpoint(payload: Dict[str, Any], _: None = Depends(require_auth)):
    confirmed = bool(payload.pop("confirmed", True))
    return {"profile": cerebro.save_profile(payload, confirmed=confirmed)}


@app.post("/api/cerebro/profile/import")
async def cerebro_import_profile_endpoint(payload: Dict[str, Any], _: None = Depends(require_auth)):
    confirmed = bool(payload.get("confirmed", True))
    prof = payload.get("profile") if isinstance(payload.get("profile"), dict) else payload
    return {"profile": cerebro.save_profile(prof, confirmed=confirmed)}


@app.post("/api/cerebro/memories")
async def cerebro_create_memory_endpoint(payload: CerebroMemoryCreate, _: None = Depends(require_auth)):
    _check_cerebro_rate_limit()
    try:
        is_slash_normal = (payload.source_type or "").strip().lower() == "slash_command"
        is_explicit_sens = bool(payload.allow_local_sensitive) or (
            (payload.layer or payload.category or "").strip().lower() == "sensitive"
        )
        sens_level = "normal" if is_slash_normal and not is_explicit_sens else (
            "sensitive" if is_explicit_sens else payload.sensitivity_level
        )
        item = cerebro.add_memory(
            content=payload.content,
            category="normal" if is_slash_normal and not is_explicit_sens else payload.category,
            layer="semantic" if is_slash_normal and not is_explicit_sens else payload.layer,
            source_type=payload.source_type,
            source_reference=payload.source_reference,
            importance_score=payload.importance_score,
            confidence_score=payload.confidence_score,
            sensitivity_level=sens_level,
            allow_secret_override=is_explicit_sens or is_slash_normal,
        )
        return {"memory": item, "memory_count": cerebro.count()}
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.get("/api/cerebro/memories")
async def cerebro_list_memories_endpoint(
    limit: int = 100,
    offset: int = 0,
    layer: Optional[str] = None,
    category: Optional[str] = None,
    status: str = "active",
    _: None = Depends(require_auth),
):
    items = cerebro.list_all(limit=limit, offset=offset, layer=layer, category=category, status=status)
    return {"memories": items, "total": cerebro.count()}


@app.get("/api/cerebro/memories/{memory_id}")
async def cerebro_get_memory_endpoint(memory_id: int, _: None = Depends(require_auth)):
    item = cerebro.get_memory(memory_id)
    if not item:
        raise HTTPException(status_code=404, detail="Memory not found.")
    return {"memory": item}


@app.patch("/api/cerebro/memories/{memory_id}")
async def cerebro_patch_memory_endpoint(memory_id: int, payload: Dict[str, Any], _: None = Depends(require_auth)):
    try:
        item = cerebro.update_memory(memory_id, payload)
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    if not item:
        raise HTTPException(status_code=404, detail="Memory not found.")
    return {"memory": item}


@app.delete("/api/cerebro/memories/{memory_id}")
async def cerebro_delete_memory_endpoint(memory_id: int, _: None = Depends(require_auth)):
    ok = cerebro.delete(memory_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Memory not found.")
    return {"deleted": True, "memory_count": cerebro.count()}


@app.post("/api/cerebro/search")
async def cerebro_search_endpoint(payload: CerebroSearchRequest, _: None = Depends(require_auth)):
    _check_cerebro_rate_limit()
    hits = cerebro.recall(
        payload.query,
        top_k=payload.top_k,
        layer=payload.layer,
        include_sensitive=payload.include_sensitive,
    )
    return {"results": hits}


@app.post("/api/cerebro/extract")
async def cerebro_extract_endpoint(payload: CerebroExtractRequest, _: None = Depends(require_auth)):
    return cerebro.process_turn_extraction(
        payload.user_message,
        payload.assistant_reply,
        private_mode=payload.private_mode,
    )


@app.post("/api/cerebro/consolidate")
async def cerebro_consolidate_endpoint(_: None = Depends(require_auth)):
    return cerebro.consolidate()


@app.get("/api/cerebro/approvals")
async def cerebro_approvals_endpoint(status: str = "pending", _: None = Depends(require_auth)):
    return {"approvals": cerebro.list_approvals(status=status)}


@app.post("/api/cerebro/approve")
async def cerebro_approve_endpoint(payload: CerebroApprovalAction, _: None = Depends(require_auth)):
    try:
        return cerebro.resolve_approval(payload.approval_id, approve=True)
    except ValueError as err:
        raise HTTPException(status_code=404, detail=str(err))


@app.post("/api/cerebro/reject")
async def cerebro_reject_endpoint(payload: CerebroApprovalAction, _: None = Depends(require_auth)):
    try:
        return cerebro.resolve_approval(payload.approval_id, approve=False)
    except ValueError as err:
        raise HTTPException(status_code=404, detail=str(err))


@app.get("/api/cerebro/graph")
async def cerebro_graph_list_endpoint(category: Optional[str] = None, _: None = Depends(require_auth)):
    return {"relationships": cerebro.list_relationships(category=category)}


@app.post("/api/cerebro/graph")
async def cerebro_graph_add_endpoint(payload: CerebroGraphCreate, _: None = Depends(require_auth)):
    try:
        rel = cerebro.add_relationship(
            payload.source_entity,
            payload.relation,
            payload.target_entity,
            category=payload.category,
            confidence_score=payload.confidence_score,
        )
        return {"relationship": rel}
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.delete("/api/cerebro/graph/{rel_id}")
async def cerebro_graph_delete_endpoint(rel_id: int, _: None = Depends(require_auth)):
    if not cerebro.delete_relationship(rel_id):
        raise HTTPException(status_code=404, detail="Relationship not found.")
    return {"deleted": True}


@app.get("/api/cerebro/projects")
async def cerebro_projects_list_endpoint(_: None = Depends(require_auth)):
    return {"projects": cerebro.list_projects()}


@app.post("/api/cerebro/projects")
async def cerebro_projects_upsert_endpoint(payload: Dict[str, Any], _: None = Depends(require_auth)):
    try:
        return {"project": cerebro.upsert_project(payload)}
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.get("/api/cerebro/goals")
async def cerebro_goals_list_endpoint(_: None = Depends(require_auth)):
    return {"goals": cerebro.list_goals()}


@app.post("/api/cerebro/goals")
async def cerebro_goals_upsert_endpoint(payload: Dict[str, Any], _: None = Depends(require_auth)):
    try:
        return {"goal": cerebro.upsert_goal(payload)}
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@app.post("/api/cerebro/documents/upload")
async def cerebro_doc_upload_endpoint(
    file: UploadFile = File(...),
    _: None = Depends(require_auth),
):
    _check_cerebro_rate_limit()
    filename = Path(file.filename or "document.txt").name
    ext = Path(filename).suffix.lower()
    allowed = {".pdf", ".txt", ".md", ".markdown", ".docx", ".json", ".csv"}
    if ext not in allowed:
        raise HTTPException(status_code=400, detail=f"Unsupported document type: {ext}. Supported: {', '.join(sorted(allowed))}")
    raw_bytes = await file.read()
    if not raw_bytes or len(raw_bytes) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Document must be non-empty and under 10 MB.")

    extracted = ""
    if ext == ".pdf":
        extracted = _extract_pdf_text(raw_bytes)
    elif ext == ".docx":
        extracted = _extract_docx_text(raw_bytes)
    else:
        extracted = raw_bytes.decode("utf-8", errors="replace")

    if not extracted.strip():
        raise HTTPException(status_code=400, detail="No readable text could be extracted from the document.")
    doc = cerebro.ingest_document(filename=filename, file_type=ext.lstrip("."), raw_text=extracted)
    return {"document": doc}


@app.get("/api/cerebro/documents")
async def cerebro_doc_list_endpoint(_: None = Depends(require_auth)):
    return {"documents": cerebro.list_documents()}


@app.delete("/api/cerebro/documents/{doc_id}")
async def cerebro_doc_delete_endpoint(doc_id: int, _: None = Depends(require_auth)):
    if not cerebro.delete_document(doc_id):
        raise HTTPException(status_code=404, detail="Document not found.")
    return {"deleted": True}


@app.post("/api/cerebro/documents/search")
async def cerebro_doc_search_endpoint(payload: CerebroSearchRequest, _: None = Depends(require_auth)):
    return {"results": cerebro.search_documents(payload.query, top_k=payload.top_k or 5)}


@app.get("/api/cerebro/export")
async def cerebro_export_endpoint(_: None = Depends(require_auth)):
    return cerebro.export_all()


@app.post("/api/cerebro/import")
async def cerebro_import_endpoint(payload: Dict[str, Any], _: None = Depends(require_auth)):
    return cerebro.import_bundle(payload)


@app.post("/api/cerebro/reset")
async def cerebro_reset_endpoint(payload: CerebroResetRequest, _: None = Depends(require_auth)):
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation (confirm=true) is required to reset Cerebro.")
    return cerebro.reset_all()


class SwaramLookupRequest(BaseModel):
    query: str
    caller_number: str = ""
    top_k: int = 3


def _verify_swaram_auth(
    x_swaram_token: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    x_ultron_token: Optional[str] = Header(default=None),
) -> None:
    swaram_tok = (os.getenv("SWARAM_TOOL_TOKEN") or "").strip()
    if swaram_tok:
        if x_swaram_token and hmac.compare_digest(x_swaram_token.strip(), swaram_tok):
            return
        if authorization:
            raw = authorization.strip()
            if raw.lower().startswith("bearer "):
                raw = raw[7:].strip()
            if hmac.compare_digest(raw, swaram_tok):
                return
    if _is_token_valid(authorization, x_ultron_token):
        return
    raise HTTPException(status_code=401, detail="Authentication required.")


_SWARAM_SYNONYM_GROUPS: List[Tuple[Tuple[str, ...], Tuple[str, ...]]] = [
    (
        ("phone", "mobile", "contact", "cell", "call number", "ph no", "போன்", "மொபைல்", "நம்பர்"),
        ("phone", "mobile", "contact", "cell"),
    ),
    (
        ("gmail", "email", "e-mail", "mail", "ஜிமெயில்", "மெயில்", "இமெயில்"),
        ("gmail", "email", "mail", "@"),
    ),
    (
        ("college mail", "college email", "kongu mail", "edu mail", "காலேஜ் மெயில்"),
        ("college", "kongu", ".edu", "mail"),
    ),
    (
        ("aadhaar", "aadhar", "adhar", "aadhaar number", "uid", "ஆதார்"),
        ("aadhaar", "aadhar", "adhar"),
    ),
    (
        ("apaar", "apar", "abc id", "academic id", "அப்பார்", "அபார்"),
        ("apaar", "apar", "abc"),
    ),
    (
        ("cgpa", "gpa", "grade", "marks", "score", "percentage", "சிஜிபிஏ", "மார்க்"),
        ("cgpa", "gpa", "grade", "semester", "sem", "percentage"),
    ),
    (
        ("pan", "pan card", "பான்"),
        ("pan",),
    ),
    (
        ("roll", "register", "reg no", "regno", "roll number", "ரெஜிஸ்டர்"),
        ("roll", "register", "reg"),
    ),
    (
        ("dob", "birth", "birthday", "பிறந்த"),
        ("dob", "birth", "birthday"),
    ),
    (
        ("address", "native", "city", "home", "where", "முகவரி", "ஊர்"),
        ("address", "native", "city", "home"),
    ),
    (
        (
            "college", "class", "timetable", "schedule", "break", "lunch", "free",
            "when to call", "call back", "available", "busy", "morning break",
            "evening break", "காலேஜ்", "பிரேக்", "லஞ்ச்", "டைம் டேபிள்", "ஃப்ரீ", "எப்போ",
        ),
        ("college", "break", "lunch", "timetable", "free", "4:15", "10:25", "12:25", "3:05", "8:45"),
    ),
]

_SWARAM_STUB_PREFIXES = (
    "sensitive file indexed locally:",
    "file on record in personal folder:",
    "image file stored in personal folder:",
)

_SWARAM_STOPWORDS = {
    "what", "is", "the", "of", "for", "his", "her", "my", "your", "me", "give",
    "tell", "please", "can", "you", "say", "share", "id", "card", "details",
    "number", "murasoli", "என்ன", "சொல்லு", "கொடு", "அவருடைய", "என்", "உன்",
}


def _swaram_is_stub(text: str) -> bool:
    return (text or "").strip().lower().startswith(_SWARAM_STUB_PREFIXES)


def _swaram_expand_terms(query: str) -> List[str]:
    q_low = (query or "").strip().lower()
    expanded: List[str] = []
    seen = set()

    def _add(term: str) -> None:
        t = term.strip().lower()
        if t and t not in seen:
            seen.add(t)
            expanded.append(t)

    # Check synonym groups against raw query (preserves Tamil & multi-word phrases)
    for triggers, targets in _SWARAM_SYNONYM_GROUPS:
        if any(trig in q_low for trig in triggers):
            for tgt in targets:
                _add(tgt)

    # Add non-stopword ASCII tokens
    for tok in re.findall(r"[a-z0-9@._]+", q_low):
        if len(tok) >= 2 and tok not in _SWARAM_STOPWORDS:
            _add(tok)

    # If the user only asked for "number" (generic), allow matching phone/aadhaar/roll
    if not expanded and "number" in q_low:
        for tgt in ("number", "phone", "aadhaar", "roll"):
            _add(tgt)

    return expanded


@app.post("/api/cerebro/swaram-lookup")
async def cerebro_swaram_lookup_endpoint(
    payload: SwaramLookupRequest,
    _: None = Depends(_verify_swaram_auth),
):
    _check_cerebro_rate_limit()
    query = (payload.query or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query is required.")

    top_k = max(1, min(int(payload.top_k or 5), 15))
    q_low = query.lower()
    terms = _swaram_expand_terms(query)

    # 1. Pull all active memories (including sensitive) so short fields like Phone/Gmail are never missed
    all_memories = cerebro.list_all(limit=300, status="active", include_sensitive=True)
    recall_hits = cerebro.recall(query, top_k=top_k, include_sensitive=True)
    recall_scores: Dict[Any, float] = {h.get("id"): float(h.get("score") or 0.0) for h in recall_hits}
    doc_hits = cerebro.search_documents(query, top_k=top_k)

    # If Tamil/synonym query missed vector recall, run a second recall with expanded English terms
    if terms and len(recall_hits) < top_k:
        extra_query = " ".join(terms[:6])
        for h in cerebro.recall(extra_query, top_k=top_k, include_sensitive=True):
            recall_scores[h.get("id")] = max(recall_scores.get(h.get("id"), 0.0), float(h.get("score") or 0.0))

    scored_memories: List[Tuple[float, Dict[str, Any]]] = []
    for item in all_memories:
        content = str(item.get("content", "")).strip()
        if not content:
            continue
        c_low = content.lower()
        cat_low = str(item.get("category", "")).lower()
        hay = f"{cat_low} {c_low}"
        is_stub = _swaram_is_stub(content)

        score = 0.0
        if q_low in hay:
            score += 10.0
        for term in terms:
            if term in hay:
                score += 3.0
            elif len(term) >= 4 and term[:4] in hay:
                # Light typo tolerance (e.g. aadhar vs aadhaar, apar vs apaar)
                score += 1.0
        # Special boost for email queries matching '@'
        if any(t in ("gmail", "email", "mail", "@") for t in terms) and "@" in c_low:
            score += 2.5

        rec_score = recall_scores.get(item.get("id"), 0.0)
        if rec_score > 0:
            score += 1.5 + (rec_score * 3.0)

        if score <= 0.0:
            continue
        if is_stub:
            score *= 0.15

        scored_memories.append((
            score,
            {
                "category": item.get("category", "general"),
                "layer": item.get("layer", ""),
                "content": content,
                "score": round(score, 4),
            },
        ))

    scored_memories.sort(key=lambda pair: pair[0], reverse=True)
    memories = [m for _, m in scored_memories[: max(top_k, 6)]]

    documents = [
        {
            "filename": d.get("filename", ""),
            "content": str(d.get("content", "")).strip()[:500],
            "score": d.get("score", 0.0),
        }
        for d in doc_hits
    ]

    real_mem = [m["content"] for m in memories if m["content"] and not _swaram_is_stub(m["content"])]
    real_docs = [d["content"] for d in documents if d["content"] and not _swaram_is_stub(d["content"])]

    # Prefer direct memory facts first, append distinct document snippets if helpful
    snippets: List[str] = []
    seen_snip = set()
    for text in real_mem[: max(top_k, 5)] + real_docs[:2]:
        key = text.lower()
        if key not in seen_snip:
            seen_snip.add(key)
            snippets.append(text)
    if not snippets:
        snippets = [m["content"] for m in memories if m["content"]] + [
            d["content"] for d in documents if d["content"]
        ]

    answer = " | ".join(snippets) if snippets else ""
    return {
        "found": bool(answer),
        "query": query,
        "matched_terms": terms,
        "caller_number": payload.caller_number,
        "answer": answer[:1800],
        "memories": memories,
        "documents": documents,
    }


@app.post("/api/cerebro/ingest-folder")
async def cerebro_ingest_folder_endpoint(payload: Optional[Dict[str, Any]] = None, _: None = Depends(require_auth)):
    import cerebro_ingest
    folder_path = ((payload or {}).get("folder_path") or "").strip() or str(cerebro_ingest.DEFAULT_FOLDER)
    bundle_out = Path(__file__).resolve().parent / "memory" / "cerebro_3_bundle.json"
    try:
        return await run_in_threadpool(cerebro_ingest.ingest_folder, folder_path, cerebro, bundle_out)
    except FileNotFoundError as err:
        raise HTTPException(status_code=404, detail=str(err))
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"Folder ingestion failed: {err}")


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "7860"))
    uvicorn.run("cloud_server:app", host="0.0.0.0", port=port, reload=False)
