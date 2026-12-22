"""
telegram_bot.py — Optional Zero-Dependency Telegram Interface for Cloud ULTRON.

Uses pure `requests` long polling against the Telegram Bot API.
Enable by setting TELEGRAM_BOT_TOKEN (and optionally TELEGRAM_ALLOWED_CHAT_ID)
in Hugging Face Space Secrets.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Optional

import requests

_running = False
_thread: Optional[threading.Thread] = None


def _poll_loop(token: str, allowed_chat_id: str) -> None:
    global _running
    import assistant

    base = f"https://api.telegram.org/bot{token}"
    offset = 0
    print("[Telegram] Bot listener started.", flush=True)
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
                chat_id = str((msg.get("chat") or {}).get("id", ""))
                text = (msg.get("text") or "").strip()
                if not chat_id or not text:
                    continue
                if allowed_chat_id and chat_id != allowed_chat_id:
                    continue
                reply = assistant.process_message(text, provider="auto") or "No response."
                # Telegram max message length is 4096 chars
                for i in range(0, len(reply), 3900):
                    requests.post(
                        f"{base}/sendMessage",
                        json={"chat_id": chat_id, "text": reply[i : i + 3900]},
                        timeout=15,
                    )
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
