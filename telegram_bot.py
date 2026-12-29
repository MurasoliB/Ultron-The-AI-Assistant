"""
telegram_bot.py — Full-Featured Zero-Dependency Telegram Interface for Cloud ULTRON.

Features:
- Pure `requests` long polling against the Telegram Bot API.
- Owner-only access lock via TELEGRAM_ALLOWED_CHAT_ID (use /myid to find yours).
- Commands: /start, /help, /myid, /status, /system, /screen, /oracle <query>, /stop.
- Supports voice messages (transcribed via Groq Whisper Large v3 / Gemini STT).
- Supports photo messages (analyzed via Gemini Vision).
- Shows live `typing` indicator and safely splits long replies (< 4096 chars).

Enable by setting TELEGRAM_BOT_TOKEN (and TELEGRAM_ALLOWED_CHAT_ID)
in Hugging Face Space Secrets or local .env.
"""

from __future__ import annotations

import base64
import os
import threading
import time
from typing import Optional

import requests

_running = False
_thread: Optional[threading.Thread] = None


def _send_action(base: str, chat_id: str, action: str = "typing") -> None:
    try:
        requests.post(f"{base}/sendChatAction", json={"chat_id": chat_id, "action": action}, timeout=5)
    except Exception:
        pass


def _send_text(base: str, chat_id: str, text: str) -> None:
    body = (text or "No response.").strip()
    for i in range(0, len(body), 3900):
        requests.post(
            f"{base}/sendMessage",
            json={"chat_id": chat_id, "text": body[i : i + 3900]},
            timeout=15,
        )


def _send_photo_bytes(base: str, chat_id: str, img_bytes: bytes, caption: str = "") -> None:
    requests.post(
        f"{base}/sendPhoto",
        data={"chat_id": chat_id, "caption": caption[:900]},
        files={"photo": ("screen.jpg", img_bytes, "image/jpeg")},
        timeout=25,
    )


def _download_telegram_file(base: str, token: str, file_id: str) -> Optional[bytes]:
    try:
        r = requests.get(f"{base}/getFile", params={"file_id": file_id}, timeout=12)
        fpath = ((r.json().get("result") or {}).get("file_path") or "").strip()
        if not fpath:
            return None
        fr = requests.get(f"https://api.telegram.org/file/bot{token}/{fpath}", timeout=25)
        return fr.content if fr.ok else None
    except Exception:
        return None


def _handle_command(base: str, chat_id: str, text: str) -> bool:
    parts = text.split(None, 1)
    cmd = parts[0].lower().split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/start", "/help"):
        _send_text(
            base,
            chat_id,
            "🤖 ULTRON Telegram Core Online\n\n"
            "Commands:\n"
            "• Just send any message to chat with ULTRON\n"
            "• Send a voice note (Whisper Large v3 STT)\n"
            "• Send a photo with caption (Gemini Vision)\n"
            "• /oracle <query> — Live web research + links\n"
            "• /status — Cloud, AI providers & bridge status\n"
            "• /system — Laptop CPU, RAM, Battery & Disk\n"
            "• /screen — Capture laptop screen photo\n"
            "• /stop — Emergency stop autonomous tasks\n"
            "• /myid — Show your Telegram Chat ID",
        )
        return True

    if cmd == "/myid":
        _send_text(base, chat_id, f"Your Telegram Chat ID: {chat_id}\nSet TELEGRAM_ALLOWED_CHAT_ID={chat_id} in Hugging Face Secrets to lock this bot to you only.")
        return True

    if cmd == "/status":
        import autonomy_engine
        info = autonomy_engine._bridge_info()
        st = autonomy_engine.get_settings()
        b_line = f"ONLINE ({info.get('device_name', 'laptop')})" if info.get("connected") else "OFFLINE"
        _send_text(
            base,
            chat_id,
            f"ULTRON Status:\n• Laptop Bridge: {b_line}\n• Mode: {st.get('mode')}\n• Active Window: {info.get('active_window') or '—'}",
        )
        return True

    if cmd == "/system":
        import autonomy_engine
        res = autonomy_engine._call_bridge("system_telemetry", {}, timeout=10.0)
        if not res["ok"]:
            _send_text(base, chat_id, res.get("error") or "Laptop bridge offline.")
            return True
        d = res["data"]
        _send_text(
            base,
            chat_id,
            f"💻 Laptop Telemetry:\n"
            f"• CPU: {d.get('cpu_percent')}%\n"
            f"• RAM: {d.get('ram_percent')}% ({d.get('ram_used_gb')}/{d.get('ram_total_gb')} GB)\n"
            f"• Disk Free: {d.get('disk_free_gb')} GB\n"
            f"• Battery: {d.get('battery_percent', 'AC')}%\n"
            f"• Uptime: {d.get('uptime_minutes')} min",
        )
        return True

    if cmd == "/screen":
        import autonomy_engine
        _send_action(base, chat_id, "upload_photo")
        res = autonomy_engine._call_bridge("capture_screen", {}, timeout=14.0)
        if not res["ok"] or not (res.get("data") or {}).get("image_b64"):
            _send_text(base, chat_id, res.get("error") or "Could not capture laptop screen (bridge offline?).")
            return True
        raw_b64 = res["data"]["image_b64"]
        if "," in raw_b64:
            raw_b64 = raw_b64.split(",", 1)[1]
        _send_photo_bytes(base, chat_id, base64.b64decode(raw_b64), "Live laptop screen")
        return True

    if cmd == "/stop":
        import autonomy_engine
        autonomy_engine._EMERGENCY_STOP = True
        for f in autonomy_engine._TASK_FLAGS.values():
            f["cancelled"] = True
        _send_text(base, chat_id, "🛑 Emergency stop triggered — active autonomous tasks cancelled.")
        return True

    if cmd == "/oracle":
        if not arg:
            _send_text(base, chat_id, "Usage: /oracle <research question>")
            return True
        import brain
        import oracle_engine
        _send_action(base, chat_id, "typing")
        clean_q = oracle_engine._clean_search_query(arg)
        hits, prov, _ = oracle_engine.run_multi_provider_search(clean_q, max_results=5)
        if not hits:
            _send_text(base, chat_id, f"No verified live web sources matched '{clean_q}'.")
            return True
        ev = "\n".join(f"[{i+1}] {h.get('title','')} — {h.get('url','')}\n{h.get('snippet','')}" for i, h in enumerate(hits[:5]))
        summary = brain.ask_ai(
            f"Summarize concisely from these verified sources for '{clean_q}'. Use [1]..[5] inline:\n\n{ev}",
            provider="auto",
        )
        src_list = "\n".join(f"[{i+1}] {h.get('title','')} — {h.get('url','')}" for i, h in enumerate(hits[:5]))
        _send_text(base, chat_id, f"🌐 ORACLE ({prov})\n\n{summary}\n\nSources:\n{src_list}")
        return True

    return False


def _process_update(base: str, token: str, allowed_chat_id: str, msg: dict) -> None:
    import assistant
    import cloud_server

    chat_id = str((msg.get("chat") or {}).get("id", ""))
    if not chat_id:
        return

    text = (msg.get("text") or msg.get("caption") or "").strip()
    # Allow /myid even before lock is configured so the owner can grab their Chat ID
    if text.split()[0].lower().split("@")[0] == "/myid" if text else False:
        _handle_command(base, chat_id, "/myid")
        return

    if allowed_chat_id and chat_id != allowed_chat_id:
        return

    # 1. Photo message (Gemini Vision)
    photos = msg.get("photo") or []
    if photos:
        _send_action(base, chat_id, "typing")
        file_id = photos[-1].get("file_id", "")
        img_bytes = _download_telegram_file(base, token, file_id)
        if not img_bytes:
            _send_text(base, chat_id, "Could not download photo from Telegram.")
            return
        reply = assistant.process_message(
            text or "Describe what is in this image accurately.",
            provider="gemini",
            image_bytes=img_bytes,
            image_mime="image/jpeg",
        )
        _send_text(base, chat_id, reply)
        return

    # 2. Voice message (Groq Whisper Large v3 STT)
    voice = msg.get("voice") or msg.get("audio")
    if voice:
        _send_action(base, chat_id, "typing")
        audio_bytes = _download_telegram_file(base, token, voice.get("file_id", ""))
        if not audio_bytes:
            _send_text(base, chat_id, "Could not download voice note.")
            return
        mime = voice.get("mime_type") or "audio/ogg"
        transcript = cloud_server._transcribe_audio_bytes(audio_bytes, "voice.ogg", mime, "en")
        if not transcript:
            _send_text(base, chat_id, "Could not transcribe voice note clearly.")
            return
        reply = assistant.process_message(transcript, provider="auto")
        _send_text(base, chat_id, f"🎙 \"{transcript}\"\n\n{reply}")
        return

    if not text:
        return

    # 3. Slash commands
    if text.startswith("/") and _handle_command(base, chat_id, text):
        return

    # 4. Normal AI chat
    _send_action(base, chat_id, "typing")
    reply = assistant.process_message(text, provider="auto") or "No response."
    _send_text(base, chat_id, reply)


def _poll_loop(token: str, allowed_chat_id: str) -> None:
    global _running
    base = f"https://api.telegram.org/bot{token}"
    offset = 0
    print(f"[Telegram] ULTRON bot started (owner_lock={'ON' if allowed_chat_id else 'OFF'}).", flush=True)
    while _running:
        try:
            resp = requests.get(
                f"{base}/getUpdates",
                params={"timeout": 25, "offset": offset},
                timeout=35,
            )
            data = resp.json()
            for update in data.get("result") or []:
                offset = update["update_id"] + 1
                msg = update.get("message") or {}
                try:
                    _process_update(base, token, allowed_chat_id, msg)
                except Exception as err:
                    cid = str((msg.get("chat") or {}).get("id", ""))
                    if cid:
                        _send_text(base, cid, f"Error: {type(err).__name__}: {err}")
        except Exception as err:
            print(f"[Telegram] Poll error: {type(err).__name__}", flush=True)
            time.sleep(5)


def start_telegram_bot_if_configured() -> bool:
    global _running, _thread
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        return False
    if _running:
        return True
    allowed = (os.getenv("TELEGRAM_ALLOWED_CHAT_ID") or "").strip()
    _running = True
    _thread = threading.Thread(
        target=_poll_loop,
        args=(token, allowed),
        name="UltronTelegramBot",
        daemon=True,
    )
    _thread.start()
    return True


def stop_telegram_bot() -> None:
    global _running
    _running = False
