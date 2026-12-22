"""
laptop_bridge.py — Ultra-Lightweight Cloud-to-Laptop Remote Control Relay for ULTRON.

Designed for slow / low-RAM Windows laptops (~15-25 MB RAM):
- NO AI models, NO Gemini/Groq SDKs, NO Whisper/Vosk, NO Tkinter HUD, NO file-index preload.
- Connects outbound to Cloud ULTRON (/ws/bridge) with optional HF_TOKEN support for Private Spaces.
- Handles screenshots, active window context, opening apps/folders/sites, media/volume/brightness,
  and falls back lazily to actions.py / tool_registry.py only if a specialized command is requested.
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import gc
import inspect
import io
import json
import os
import subprocess
import sys
import webbrowser
from urllib.parse import quote, quote_plus

from dotenv import load_dotenv

load_dotenv()

try:
    import websockets
except ImportError:
    print("[Bridge] Missing dependency. Run: pip install websockets")
    sys.exit(1)

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Fast app map so simple open/close commands never need to import the heavy commands.py module
_FAST_APPS = {
    "notepad": "notepad.exe",
    "calc": "calc.exe",
    "calculator": "calc.exe",
    "paint": "mspaint.exe",
    "explorer": "explorer.exe",
    "file explorer": "explorer.exe",
    "cmd": "cmd.exe",
    "command prompt": "cmd.exe",
    "terminal": "wt.exe",
    "powershell": "powershell.exe",
    "task manager": "taskmgr.exe",
    "settings": "ms-settings:",
    "code": "code",
    "vs code": "code",
    "vscode": "code",
    "chrome": "chrome",
    "brave": "brave",
    "edge": "msedge",
}

_SKIP_TITLES = {
    "",
    "Program Manager",
    "Windows Input Experience",
    "Default IME",
    "MSCTFIME UI",
    "ULTRON Core",
    "ULTRON // LITE CLOUD BRIDGE",
}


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


def _get_lightweight_context() -> str:
    """Minimal-memory active window & visible app snapshot using only Win32 user32."""
    if sys.platform != "win32":
        return "[LAPTOP CONTEXT]\nPlatform: non-Windows"
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        title_buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, title_buf, 512)
        active_title = title_buf.value.strip()

        visible_titles = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def _enum_cb(h, _):
            if user32.IsWindowVisible(h) and not user32.IsIconic(h):
                buf = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(h, buf, 256)
                t = buf.value.strip()
                if t and t not in _SKIP_TITLES and t not in visible_titles:
                    visible_titles.append(t[:85])
            return len(visible_titles) < 8

        user32.EnumWindows(_enum_cb, 0)

        lines = ["[LIVE LAPTOP SCREEN & USER ACTIVITY]"]
        lines.append(f"Active Window: \"{active_title or 'Desktop'}\"")
        if visible_titles:
            lines.append("Visible Windows on Screen:")
            for t in visible_titles:
                lines.append(f"- {t}")
        return "\n".join(lines)
    except Exception:
        return "[LAPTOP CONTEXT]\nConnected (minimal mode)"


def _capture_screen_light(save_to_desktop: bool = False) -> dict:
    """Capture screen with minimal RAM, free buffers immediately."""
    img = None
    buf = None
    try:
        from PIL import Image, ImageGrab

        if sys.platform == "win32":
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

        try:
            img = ImageGrab.grab(all_screens=True)
        except Exception:
            img = ImageGrab.grab()

        img = img.convert("RGB")
        if save_to_desktop:
            desktop_path = os.path.join(
                os.path.expanduser("~"), "Desktop", "ultron_screenshot.png"
            )
            img.save(desktop_path, format="PNG")

        w, h = img.size
        if w > 1280:
            ratio = 1280 / float(w)
            img = img.resize((1280, max(1, int(h * ratio))), Image.Resampling.LANCZOS)
        out_w, out_h = img.size

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=78, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return {
            "image_b64": b64,
            "image_mime": "image/jpeg",
            "width": out_w,
            "height": out_h,
        }
    except Exception as err:
        return {"image_b64": None, "error": f"{type(err).__name__}: {err}"}
    finally:
        if buf is not None:
            buf.close()
        del img, buf
        gc.collect()


def _close_browser_tab(keyword: str) -> str:
    """Close a specific browser tab matching `keyword` via UI Automation (Brave/Chrome/Edge/Firefox)."""
    kw = (keyword or "").strip().lower()
    if kw in ("", "current", "this", "this tab", "active", "active tab"):
        try:
            import pyautogui
            pyautogui.hotkey("ctrl", "w")
            return "Closed the active browser tab."
        except Exception as err:
            return f"Could not close active tab: {err}"

    if sys.platform != "win32":
        return "Tab closing is only supported on Windows."

    try:
        import uiautomation as auto

        browser_tokens = ("brave", "chrome", "edge", "firefox", "opera", "vivaldi")
        with auto.UIAutomationInitializerInThread():
            root = auto.GetRootControl()
            for win in root.GetChildren():
                win_name = (win.Name or "").lower()
                if not any(b in win_name for b in browser_tokens):
                    continue
                # Find TabItemControls in this browser window
                def _find_tab(ctrl, depth=0):
                    if depth > 10:
                        return None
                    try:
                        ctype = ctrl.ControlTypeName
                        name = (ctrl.Name or "").strip()
                        if ctype == "TabItemControl" and name and kw in name.lower():
                            return ctrl
                        for child in ctrl.GetChildren():
                            found = _find_tab(child, depth + 1)
                            if found is not None:
                                return found
                    except Exception:
                        pass
                    return None

                tab = _find_tab(win)
                if tab is not None:
                    tab_title = (tab.Name or kw)[:80]
                    # Prefer clicking the tab's embedded Close button directly so we don't steal focus
                    for sub in tab.GetChildren():
                        if sub.ControlTypeName == "ButtonControl" and "close" in (sub.Name or "").lower():
                            try:
                                sub.GetInvokePattern().Invoke()
                                return f"Closed browser tab: {tab_title}"
                            except Exception:
                                try:
                                    sub.Click(simulateMove=False)
                                    return f"Closed browser tab: {tab_title}"
                                except Exception:
                                    pass
                    # Fallback: select the tab and send Ctrl+W
                    try:
                        tab.GetSelectionItemPattern().Select()
                    except Exception:
                        try:
                            tab.Click(simulateMove=False)
                        except Exception:
                            pass
                    try:
                        import pyautogui
                        pyautogui.hotkey("ctrl", "w")
                        return f"Closed browser tab: {tab_title}"
                    except Exception as err:
                        return f"Found tab '{tab_title}' but could not close it: {err}"
        return f"Could not find an open browser tab matching '{keyword}'."
    except Exception as err:
        return f"Could not close tab '{keyword}': {type(err).__name__}: {err}"


def _resolve_top_youtube_url(query: str) -> str:
    """Resolve the direct watch URL of the top YouTube video for `query` (zero extra deps)."""
    search_url = f"https://www.youtube.com/results?search_query={quote_plus(query)}"
    try:
        import re
        import urllib.request

        req = urllib.request.Request(
            search_url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
        match = re.search(r'"videoId":"([a-zA-Z0-9_-]{11})"', html)
        if match:
            return f"https://www.youtube.com/watch?v={match.group(1)}"
    except Exception:
        pass
    return search_url


def _fast_execute_action(action_type: str, target: str = "", extra: str = "") -> str | None:
    """Execute common Windows actions with zero heavy imports."""
    t = (target or "").strip()
    t_low = t.lower()

    if action_type == "close_tab":
        return _close_browser_tab(t)

    if action_type == "screenshot":
        res = _capture_screen_light(save_to_desktop=True)
        if res.get("image_b64"):
            return "Screenshot captured on your laptop and saved to Desktop."
        return f"Could not capture screenshot: {res.get('error', 'unknown error')}"

    if action_type == "open_website":
        site = t.split("|", 1)[0].strip()
        url = site if site.startswith(("http://", "https://")) else f"https://{site}"
        webbrowser.open(url)
        return f"Opening {site} on your laptop."

    if action_type == "web_search":
        webbrowser.open(f"https://www.google.com/search?q={quote_plus(t)}")
        return f"Searching Google for {t} on your laptop."

    if action_type == "play_youtube":
        url = _resolve_top_youtube_url(t)
        webbrowser.open(url)
        if "watch?v=" in url:
            return f"Playing {t} directly on YouTube (single tab)."
        return f"Opened YouTube search for {t}."

    if action_type == "open_folder":
        folder = os.path.abspath(os.path.expandvars(os.path.expanduser(t)))
        if os.path.isdir(folder):
            os.startfile(folder)
            return f"Opened folder {os.path.basename(folder)} on your laptop."
        return f"Folder not found: {folder}"

    if action_type == "open_app" and t_low in _FAST_APPS:
        cmd = _FAST_APPS[t_low]
        try:
            if cmd.endswith(":"):
                os.startfile(cmd)
            else:
                subprocess.Popen(cmd, shell=True)
            return f"Opened {t} on your laptop."
        except Exception as err:
            return f"Could not open {t}: {err}"

    if action_type == "lock":
        subprocess.Popen(["rundll32.exe", "user32.dll,LockWorkStation"], shell=False)
        return "Laptop workstation locked."

    if action_type == "show_desktop":
        try:
            import pyautogui
            pyautogui.hotkey("win", "d")
            return "Showing laptop desktop."
        except Exception:
            pass

    if action_type == "media_toggle":
        try:
            import pyautogui
            pyautogui.press("playpause")
            return "Toggled media playback on your laptop."
        except Exception:
            pass

    if action_type == "media_next":
        try:
            import pyautogui
            pyautogui.press("nexttrack")
            return "Skipped to next track on your laptop."
        except Exception:
            pass

    if action_type == "system_stats":
        try:
            import psutil
            cpu = psutil.cpu_percent(interval=0.2)
            ram = psutil.virtual_memory().percent
            bat = psutil.sensors_battery()
            b_str = f"Battery {bat.percent}%" if bat else "AC Power"
            return f"Laptop CPU {cpu}%, RAM {ram}%, {b_str}."
        except Exception as err:
            return f"Stats unavailable: {err}"

    return None


def _handle_rpc_sync(method: str, params: dict) -> dict:
    try:
        if method == "capture_screen":
            return _capture_screen_light(save_to_desktop=False)

        if method == "get_context":
            return {"context": _get_lightweight_context()}

        if method == "execute_action":
            act = params.get("action_type", "")
            tgt = params.get("target", "")
            ext = params.get("extra", "")
            fast = _fast_execute_action(act, tgt, ext)
            if fast is not None:
                return {"result": fast}
            # Lazy fallback to full actions.py only when needed
            import actions
            return {"result": actions.execute_action(act, tgt, ext)}

        if method == "execute_command":
            cmd = params.get("command", "")
            ctx = params.get("context", "")
            # Fast path for screenshot / basic system commands without heavy imports
            c_low = (cmd or "").strip().lower()
            if "screenshot" in c_low or "capture screen" in c_low:
                return {"result": _fast_execute_action("screenshot", "")}
            from tool_registry import tool_registry
            return {"result": tool_registry.execute_native_command(cmd, context=ctx)}

        return {"error": f"Unknown RPC method: {method}"}
    except Exception as err:
        return {"error": f"{type(err).__name__}: {err}"}


def _build_ws_connect_kwargs(headers: dict) -> dict:
    kwargs = {
        "ping_interval": 25,
        "ping_timeout": 20,
        "max_size": 12 * 1024 * 1024,
    }
    if not headers:
        return kwargs
    sig = inspect.signature(websockets.connect)
    if "additional_headers" in sig.parameters:
        kwargs["additional_headers"] = headers
    elif "extra_headers" in sig.parameters:
        kwargs["extra_headers"] = headers
    return kwargs


async def run_bridge() -> None:
    raw_url = os.getenv("ULTRON_CLOUD_URL", "").strip()
    if len(sys.argv) > 1 and sys.argv[1].strip():
        raw_url = sys.argv[1].strip()
    bridge_token = (
        os.getenv("ULTRON_BRIDGE_TOKEN") or os.getenv("ULTRON_CLOUD_PASSWORD") or ""
    ).strip()
    hf_token = (os.getenv("HF_TOKEN") or "").strip()

    ws_url = _normalize_ws_url(raw_url, bridge_token)
    if not ws_url:
        print("[Bridge] Set ULTRON_CLOUD_URL in .env, e.g.:")
        print("         ULTRON_CLOUD_URL=https://murasoli-ultron.hf.space")
        print("         ULTRON_BRIDGE_TOKEN=<your_ultron_cloud_password>")
        print("         HF_TOKEN=<your_hf_read_or_write_token>  (only needed for Private Space)")
        sys.exit(1)

    headers = {}
    if bridge_token:
        headers["X-Bridge-Token"] = bridge_token
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"

    connect_kwargs = _build_ws_connect_kwargs(headers)

    print("[Bridge] Starting ULTRON Ultra-Lite Laptop Bridge...")
    while True:
        try:
            async with websockets.connect(ws_url, **connect_kwargs) as ws:
                print("[Bridge] CONNECTED! Cloud ULTRON can now control your laptop with minimal RAM.")

                async def heartbeat_loop():
                    while True:
                        await asyncio.sleep(20)
                        ctx = await asyncio.to_thread(_get_lightweight_context)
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
            msg = str(err)
            if "401" in msg or "403" in msg or "4001" in msg:
                print(
                    "[Bridge] Auth rejected! Check ULTRON_BRIDGE_TOKEN (and HF_TOKEN if Space is Private)."
                )
            else:
                print(f"[Bridge] Reconnecting in 5s ({type(err).__name__}: {msg[:100]})...")
            await asyncio.sleep(5)


if __name__ == "__main__":
    try:
        asyncio.run(run_bridge())
    except KeyboardInterrupt:
        print("[Bridge] Stopped.")
