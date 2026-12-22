"""
laptop_bridge.py — Ultra-Lightweight Cloud-to-Laptop Thin Relay for ULTRON.

Runs on your Windows laptop using minimal RAM (~20-30 MB):
- NO AI models, NO Tkinter dashboard animations, NO local Whisper/Vosk, NO heavy file index preload.
- Connects outbound to your Cloud ULTRON server (/ws/bridge) so Cloud ULTRON can:
  1. Capture your laptop screen or active window context on request.
  2. Execute Windows actions (open apps, folders, websites, volume, brightness, hotkeys).
  3. Trigger local native commands (filesystem tools, WhatsApp desktop, Code Agent).
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from urllib.parse import quote

from dotenv import load_dotenv
load_dotenv()

try:
    import websockets
except ImportError:
    print("[Bridge] Install websockets: pip install websockets")
    sys.exit(1)


def _normalize_ws_url(raw_url: str, token: str) -> str:
    url = (raw_url or "").strip().rstrip("/")
    if not url:
        return ""
    if url.startswith("https://"):
        url = "wss://" + url[len("https://"):]
    elif url.startswith("http://"):
        url = "ws://" + url[len("http://"):]
    elif not url.startswith(("ws://", "wss://")):
        url = "wss://" + url
    if not url.endswith("/ws/bridge"):
        url = url + "/ws/bridge"
    if token:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}token={quote(token)}"
    return url


def _handle_rpc_sync(method: str, params: dict) -> dict:
    try:
        if method == "capture_screen":
            from screen_vision import capture_screen
            captured = capture_screen(max_width=1600, quality=85)
            if not captured:
                return {"image_b64": None}
            raw, mime, w, h = captured
            return {
                "image_b64": base64.b64encode(raw).decode("ascii"),
                "image_mime": mime,
                "width": w,
                "height": h,
            }

        if method == "get_context":
            from screen_vision import screen_observer
            return {"context": screen_observer.build_context_block(include_uia=True)}

        if method == "execute_action":
            import actions
            res = actions.execute_action(
                params.get("action_type", ""),
                params.get("target", ""),
                params.get("extra", ""),
            )
            return {"result": res}

        if method == "execute_command":
            from tool_registry import tool_registry
            res = tool_registry.execute_native_command(
                params.get("command", ""),
                context=params.get("context", ""),
            )
            return {"result": res}

        return {"error": f"Unknown RPC method: {method}"}
    except Exception as err:
        return {"error": f"{type(err).__name__}: {err}"}


async def run_bridge() -> None:
    raw_url = os.getenv("ULTRON_CLOUD_URL", "").strip()
    if len(sys.argv) > 1 and sys.argv[1].strip():
        raw_url = sys.argv[1].strip()
    token = (os.getenv("ULTRON_BRIDGE_TOKEN") or os.getenv("ULTRON_CLOUD_PASSWORD") or "").strip()

    ws_url = _normalize_ws_url(raw_url, token)
    if not ws_url:
        print("[Bridge] Set ULTRON_CLOUD_URL in .env or pass it as an argument, e.g.:")
        print("         python laptop_bridge.py https://your-user-ultron.hf.space")
        sys.exit(1)

    from screen_vision import start_screen_observer, screen_observer
    start_screen_observer()

    print(f"[Bridge] Connecting to Cloud ULTRON...")
    while True:
        try:
            async with websockets.connect(
                ws_url,
                ping_interval=20,
                ping_timeout=20,
                max_size=16 * 1024 * 1024,
            ) as ws:
                print("[Bridge] Connected! Cloud ULTRON now has lightweight laptop access.")

                async def heartbeat_loop():
                    while True:
                        await asyncio.sleep(10)
                        ctx = await asyncio.to_thread(
                            screen_observer.build_context_block, False
                        )
                        await ws.send(json.dumps({"type": "heartbeat", "context": ctx}))

                hb_task = asyncio.create_task(heartbeat_loop())
                try:
                    async for raw_msg in ws:
                        data = json.loads(raw_msg)
                        if data.get("type") == "rpc":
                            req_id = data.get("id")
                            method = data.get("method", "")
                            params = data.get("params") or {}
                            payload = await asyncio.to_thread(_handle_rpc_sync, method, params)
                            await ws.send(
                                json.dumps(
                                    {"type": "rpc_result", "id": req_id, "payload": payload}
                                )
                            )
                finally:
                    hb_task.cancel()
        except Exception as err:
            print(f"[Bridge] Reconnecting in 5s ({type(err).__name__})...")
            await asyncio.sleep(5)


if __name__ == "__main__":
    try:
        asyncio.run(run_bridge())
    except KeyboardInterrupt:
        print("[Bridge] Stopped.")
