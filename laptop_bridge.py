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


def _norm_to_pixels(norm_x: float, norm_y: float) -> tuple[int, int]:
    """Convert normalized 0..1000 coordinates to actual DPI-aware laptop screen pixels."""
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    import pyautogui
    pyautogui.FAILSAFE = False
    sw, sh = pyautogui.size()
    nx = max(0.0, min(1000.0, float(norm_x)))
    ny = max(0.0, min(1000.0, float(norm_y)))
    px = max(0, min(sw - 1, int(round((nx / 1000.0) * sw))))
    py = max(0, min(sh - 1, int(round((ny / 1000.0) * sh))))
    return px, py


def _parse_xy_and_mode(target: str) -> tuple[float, float, str]:
    main_part, _, mode = (target or "").partition("|")
    parts = [p.strip() for p in main_part.replace(";", ",").split(",") if p.strip()]
    if len(parts) < 2:
        raise ValueError("Expected 'x,y' coordinates.")
    return float(parts[0]), float(parts[1]), (mode or "left").strip().lower()


def _click_ui_element(label: str) -> str:
    """Find a visible UI element matching `label` on the foreground window and click it."""
    kw = (label or "").strip().lower()
    if not kw:
        return "Specify a UI button or element name to click."
    if sys.platform != "win32":
        return "UI element clicking is only supported on Windows."
    try:
        import pyautogui
        import uiautomation as auto

        pyautogui.FAILSAFE = False
        with auto.UIAutomationInitializerInThread():
            fg = auto.GetForegroundControl()
            if not fg:
                return "No active window found."

            def _search(ctrl, depth=0):
                if depth > 9:
                    return None
                try:
                    name = (ctrl.Name or "").strip()
                    ctype = ctrl.ControlTypeName or ""
                    if (
                        name
                        and kw in name.lower()
                        and ctype in (
                            "ButtonControl", "TabItemControl", "MenuItemControl",
                            "HyperlinkControl", "CheckBoxControl", "RadioButtonControl",
                            "EditControl", "ListItemControl", "TextControl",
                        )
                    ):
                        rect = ctrl.BoundingRectangle
                        if rect and rect.width() > 2 and rect.height() > 2:
                            return ctrl
                    for child in ctrl.GetChildren():
                        found = _search(child, depth + 1)
                        if found is not None:
                            return found
                except Exception:
                    pass
                return None

            el = _search(fg)
            if el is None:
                return f"Could not find UI element '{label}' in the active window."
            rect = el.BoundingRectangle
            cx = (rect.left + rect.right) // 2
            cy = (rect.top + rect.bottom) // 2
            pyautogui.moveTo(cx, cy, duration=0.22)
            pyautogui.click(cx, cy)
            return f"Clicked '{(el.Name or label)[:60]}' at ({cx}, {cy})."
    except Exception as err:
        return f"UI click failed: {type(err).__name__}: {err}"


def _fast_execute_action(action_type: str, target: str = "", extra: str = "") -> str | None:
    """Execute common Windows actions with zero heavy imports."""
    t = (target or "").strip()
    t_low = t.lower()

    if action_type == "mouse_move":
        try:
            nx, ny, _ = _parse_xy_and_mode(t)
            px, py = _norm_to_pixels(nx, ny)
            import pyautogui
            pyautogui.moveTo(px, py, duration=0.25)
            return f"Moved mouse cursor to ({px}, {py})."
        except Exception as err:
            return f"Could not move mouse: {err}"

    if action_type == "mouse_click":
        try:
            nx, ny, mode = _parse_xy_and_mode(t)
            px, py = _norm_to_pixels(nx, ny)
            import pyautogui
            pyautogui.moveTo(px, py, duration=0.22)
            if mode == "double":
                pyautogui.doubleClick(px, py)
                return f"Double-clicked at ({px}, {py})."
            if mode == "right":
                pyautogui.rightClick(px, py)
                return f"Right-clicked at ({px}, {py})."
            pyautogui.click(px, py)
            return f"Clicked at ({px}, {py})."
        except Exception as err:
            return f"Could not click mouse: {err}"

    if action_type == "click_ui":
        return _click_ui_element(t)

    if action_type == "scroll":
        try:
            direction, _, amt_str = t_low.partition("|")
            direction = direction.strip() or "down"
            clicks = int(amt_str.strip()) if amt_str.strip().isdigit() else 5
            import pyautogui
            if direction in ("up", "u"):
                pyautogui.scroll(clicks * 120)
                return f"Scrolled up ({clicks})."
            if direction in ("down", "d"):
                pyautogui.scroll(-clicks * 120)
                return f"Scrolled down ({clicks})."
            if direction in ("left", "l"):
                pyautogui.hscroll(-clicks * 120)
                return f"Scrolled left ({clicks})."
            if direction in ("right", "r"):
                pyautogui.hscroll(clicks * 120)
                return f"Scrolled right ({clicks})."
            pyautogui.scroll(-clicks * 120)
            return f"Scrolled down ({clicks})."
        except Exception as err:
            return f"Scroll failed: {err}"

    if action_type == "type_text":
        if not t:
            return "No text provided to type."
        try:
            import pyautogui
            pyautogui.FAILSAFE = False
            pyautogui.write(t, interval=0.015)
            return f"Typed text ({len(t)} characters)."
        except Exception as err:
            return f"Typing failed: {err}"

    if action_type == "press_key":
        if not t_low:
            return "Specify a key to press."
        try:
            import pyautogui
            pyautogui.FAILSAFE = False
            pyautogui.press(t_low)
            return f"Pressed '{t_low}'."
        except Exception as err:
            return f"Key press failed: {err}"

    if action_type == "hotkey":
        try:
            keys = [k.strip().lower() for k in t.split("+") if k.strip()]
            if not keys:
                return "Specify hotkey keys."
            import pyautogui
            pyautogui.FAILSAFE = False
            pyautogui.hotkey(*keys)
            return f"Executed shortcut {'+'.join(keys)}."
        except Exception as err:
            return f"Hotkey failed: {err}"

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


def _get_bridge_device_info() -> dict:
    import platform
    import socket
    caps = ["vision", "desktop", "browser", "files", "system"]
    try:
        import playwright  # noqa: F401
        caps.append("playwright")
    except Exception:
        pass
    try:
        import uiautomation  # noqa: F401
        caps.append("uiautomation")
    except Exception:
        pass
    return {
        "device_name": socket.gethostname(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "capabilities": caps,
    }


def _bridge_audit(method: str, outcome: str, detail: str = "") -> None:
    try:
        import time
        audit_path = os.path.join(_BASE_DIR, "memory", "bridge_audit.jsonl")
        os.makedirs(os.path.dirname(audit_path), exist_ok=True)
        entry = {"ts": time.time(), "method": method, "outcome": outcome, "detail": str(detail)[:240]}
        with open(audit_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


_BLOCKED_PATH_PARTS = (
    ".ssh", ".gnupg", ".env", "id_rsa", "id_ed25519", "credentials",
    "login data", "cookies", "web data", "appdata\\local\\google\\chrome\\user data",
    "appdata\\local\\microsoft\\edge\\user data",
)


def _allowed_roots() -> list[str]:
    env_dirs = (os.getenv("ULTRON_BRIDGE_ALLOW_DIRS") or "").strip()
    if env_dirs:
        return [os.path.abspath(d.strip()) for d in env_dirs.split(";") if d.strip()]
    home = os.path.expanduser("~")
    return [
        os.path.abspath(os.path.join(home, "Documents")),
        os.path.abspath(os.path.join(home, "Desktop")),
        os.path.abspath(os.path.join(home, "Downloads")),
        os.path.abspath(_BASE_DIR),
    ]


def _resolve_safe_path(raw_path: str) -> str:
    roots = _allowed_roots()
    if not raw_path or not raw_path.strip():
        return roots[0]
    p = os.path.expanduser(raw_path.strip())
    if not os.path.isabs(p):
        p = os.path.join(roots[0], p)
    abs_p = os.path.abspath(p)
    low = abs_p.lower()
    if any(b in low for b in _BLOCKED_PATH_PARTS):
        raise PermissionError("Access to sensitive credential/browser path is blocked.")
    if not any(abs_p.lower() == r.lower() or abs_p.lower().startswith(r.lower() + os.sep) for r in roots):
        raise PermissionError(f"Path outside allowed directories: {roots}")
    return abs_p


def _system_telemetry() -> dict:
    import time
    import psutil
    cpu = psutil.cpu_percent(interval=0.15)
    vm = psutil.virtual_memory()
    disk = psutil.disk_usage(os.path.abspath(os.sep))
    bat = psutil.sensors_battery()
    uptime_s = int(time.time() - psutil.boot_time())
    procs = []
    for p in psutil.process_iter(["name", "memory_info"]):
        try:
            mem_mb = round((p.info["memory_info"].rss if p.info["memory_info"] else 0) / (1024 * 1024), 1)
            if mem_mb > 15:
                procs.append({"name": p.info["name"] or "?", "ram_mb": mem_mb})
        except Exception:
            pass
    procs.sort(key=lambda x: x["ram_mb"], reverse=True)
    return {
        "cpu_percent": cpu,
        "ram_percent": vm.percent,
        "ram_used_gb": round(vm.used / (1024 ** 3), 2),
        "ram_total_gb": round(vm.total / (1024 ** 3), 2),
        "disk_free_gb": round(disk.free / (1024 ** 3), 1),
        "disk_total_gb": round(disk.total / (1024 ** 3), 1),
        "battery_percent": bat.percent if bat else None,
        "battery_plugged": bat.power_plugged if bat else None,
        "uptime_minutes": uptime_s // 60,
        "top_processes": procs[:8],
    }


def _list_windows() -> dict:
    if sys.platform != "win32":
        return {"active": "", "resolution": "", "windows": []}
    user32 = ctypes.windll.user32
    sw, sh = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    fg = user32.GetForegroundWindow()
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(fg, buf, 512)
    active = buf.value.strip()
    wins = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _cb(h, _):
        if user32.IsWindowVisible(h):
            tb = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(h, tb, 256)
            t = tb.value.strip()
            if t and t not in _SKIP_TITLES and t not in wins:
                wins.append(t[:90])
        return len(wins) < 25

    user32.EnumWindows(_cb, 0)
    return {"active": active, "resolution": f"{sw}x{sh}", "windows": wins}


def _window_op(op: str, target: str) -> str:
    if sys.platform != "win32":
        return "Window operations require Windows."
    kw = (target or "").strip().lower()
    if not kw:
        return "Target window title is required."
    user32 = ctypes.windll.user32
    found = [None]

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _cb(h, _):
        if user32.IsWindowVisible(h):
            tb = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(h, tb, 256)
            if kw in tb.value.lower():
                found[0] = (h, tb.value.strip())
                return False
        return True

    user32.EnumWindows(_cb, 0)
    if not found[0]:
        return f"No visible window matching '{target}'."
    hwnd, title = found[0]
    if op == "minimize_window":
        user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
        return f"Minimized '{title}'."
    if op == "maximize_window":
        user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
        return f"Maximized '{title}'."
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    return f"Focused '{title}'."


def _files_op(params: dict) -> dict:
    op = (params.get("op") or "list").strip().lower()
    path = _resolve_safe_path(params.get("path") or "")
    if op == "list":
        if not os.path.isdir(path):
            raise FileNotFoundError(f"Directory not found: {path}")
        items = []
        for entry in sorted(os.scandir(path), key=lambda e: (not e.is_dir(), e.name.lower()))[:60]:
            items.append({"name": entry.name, "is_dir": entry.is_dir()})
        return {"path": path, "items": items}
    if op == "search":
        q = (params.get("query") or "").strip().lower()
        hits = []
        for root, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if d.lower() not in (".git", "node_modules", "venv", "__pycache__")]
            for fname in files:
                if not q or q in fname.lower():
                    hits.append(os.path.join(root, fname))
                    if len(hits) >= 30:
                        return {"query": q, "matches": hits}
        return {"query": q, "matches": hits}
    if op == "read_text":
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return {"path": path, "content": f.read(8000)}
    if op == "mkdir":
        os.makedirs(path, exist_ok=True)
        return {"created": path}
    if op == "write_text":
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(str(params.get("content") or ""))
        return {"written": path, "bytes": os.path.getsize(path)}
    if op == "rename":
        new_name = os.path.basename((params.get("new_name") or "").strip())
        if not new_name:
            raise ValueError("new_name is required.")
        dest = _resolve_safe_path(os.path.join(os.path.dirname(path), new_name))
        os.rename(path, dest)
        return {"from": path, "to": dest}
    raise ValueError(f"Unsupported files_op: {op}")


def _browser_op(params: dict) -> dict:
    op = (params.get("op") or "open_url").strip().lower()
    if op == "open_url":
        url = (params.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        webbrowser.open(url)
        return {"result": f"Opened {url} in default browser."}
    if op == "search_google":
        q = (params.get("query") or "").strip()
        url = f"https://www.google.com/search?q={quote_plus(q)}"
        webbrowser.open(url)
        return {"result": f"Searched Google for '{q}'."}
    if op == "search_youtube":
        q = (params.get("query") or "").strip()
        url = _resolve_top_youtube_url(q)
        webbrowser.open(url)
        return {"result": f"Opened YouTube for '{q}': {url}"}
    raise ValueError(f"Unsupported browser_op: {op}")


_RECENT_RPC_IDS: dict[str, float] = {}
_TYPE_CANCEL = False


def _type_code_safely(code: str, delay_ms: int = 18, strip_indent: bool = False) -> dict:
    """Type code character-by-character into the focused window. Failsafe corner & stop_typing abort."""
    global _TYPE_CANCEL
    import time
    import pyautogui

    text = (code or "").replace("\r\n", "\n").replace("\r", "\n")
    if not text:
        return {"typed": 0, "stopped": False, "result": "Nothing to type."}
    if len(text) > 12000:
        return {"typed": 0, "stopped": False, "error": "Code too long (max 12,000 chars)."}

    _TYPE_CANCEL = False
    pyautogui.FAILSAFE = True  # Moving mouse to top-left corner immediately aborts
    interval = max(0.005, min(float(delay_ms) / 1000.0, 0.15))
    lines = text.split("\n")
    typed_chars = 0

    try:
        for i, raw_line in enumerate(lines):
            if _TYPE_CANCEL:
                return {"typed": typed_chars, "stopped": True, "result": f"Stopped after {typed_chars} chars."}
            line = raw_line.lstrip() if strip_indent else raw_line
            if line:
                for ch in line:
                    if _TYPE_CANCEL:
                        return {"typed": typed_chars, "stopped": True, "result": f"Stopped after {typed_chars} chars."}
                    pyautogui.write(ch, interval=0)
                    typed_chars += 1
                    time.sleep(interval)
            if i < len(lines) - 1:
                pyautogui.press("enter")
                time.sleep(max(interval, 0.03))
        return {"typed": typed_chars, "stopped": False, "result": f"Typed {typed_chars} chars across {len(lines)} line(s)."}
    except pyautogui.FailSafeException:
        return {"typed": typed_chars, "stopped": True, "result": "Aborted by mouse failsafe (top-left corner)."}


def _handle_rpc_sync(method: str, params: dict, req_id: str = "") -> dict:
    global _TYPE_CANCEL
    import time
    if req_id:
        now = time.time()
        for k in [k for k, v in _RECENT_RPC_IDS.items() if now - v > 180]:
            _RECENT_RPC_IDS.pop(k, None)
        if req_id in _RECENT_RPC_IDS:
            return {"error": "Duplicate RPC ID rejected."}
        _RECENT_RPC_IDS[req_id] = now

    try:
        if method == "stop_typing":
            _TYPE_CANCEL = True
            _bridge_audit(method, "ok")
            return {"stopped": True}

        if method == "type_code":
            code = str(params.get("code") or "")
            delay_ms = int(params.get("delay_ms") or 18)
            strip_indent = bool(params.get("strip_indent", False))
            res = _type_code_safely(code, delay_ms=delay_ms, strip_indent=strip_indent)
            _bridge_audit(method, "ok", f"chars={len(code)} strip_indent={strip_indent}")
            return res

        if method == "capture_screen":
            res = _capture_screen_light(save_to_desktop=False)
            _bridge_audit(method, "ok")
            return res

        if method == "get_context":
            return {"context": _get_lightweight_context()}

        if method == "system_telemetry":
            return _system_telemetry()

        if method == "list_windows":
            return _list_windows()

        if method in ("focus_window", "minimize_window", "maximize_window"):
            msg = _window_op(method, params.get("target", ""))
            _bridge_audit(method, "ok", msg)
            return {"result": msg}

        if method == "files_op":
            res = _files_op(params)
            _bridge_audit(method, "ok", f"{params.get('op')} {params.get('path', '')}")
            return res

        if method == "browser_op":
            res = _browser_op(params)
            _bridge_audit(method, "ok", f"{params.get('op')} {params.get('url') or params.get('query', '')}")
            return res

        if method == "get_audit":
            audit_path = os.path.join(_BASE_DIR, "memory", "bridge_audit.jsonl")
            if not os.path.isfile(audit_path):
                return {"audit": []}
            with open(audit_path, "r", encoding="utf-8") as f:
                lines = f.readlines()[-50:]
            return {"audit": [json.loads(l) for l in reversed(lines) if l.strip()]}

        if method == "execute_action":
            act = params.get("action_type", "")
            tgt = params.get("target", "")
            ext = params.get("extra", "")
            fast = _fast_execute_action(act, tgt, ext)
            if fast is not None:
                _bridge_audit(method, "ok", f"{act}:{tgt}")
                return {"result": fast}
            import actions
            out = actions.execute_action(act, tgt, ext)
            _bridge_audit(method, "ok", f"{act}:{tgt}")
            return {"result": out}

        if method == "execute_command":
            cmd = params.get("command", "")
            ctx = params.get("context", "")
            c_low = (cmd or "").strip().lower()
            if "screenshot" in c_low or "capture screen" in c_low:
                return {"result": _fast_execute_action("screenshot", "")}
            from tool_registry import tool_registry
            out = tool_registry.execute_native_command(cmd, context=ctx)
            _bridge_audit(method, "ok", cmd[:100])
            return {"result": out}

        return {"error": f"Unknown RPC method: {method}"}
    except Exception as err:
        _bridge_audit(method, "error", f"{type(err).__name__}: {err}")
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
                dev_info = await asyncio.to_thread(_get_bridge_device_info)
                await ws.send(json.dumps({"type": "hello", "device": dev_info}))
                print(f"[Bridge] CONNECTED as {dev_info['device_name']}! Cloud ULTRON can now control your laptop safely.")

                async def heartbeat_loop():
                    while True:
                        await asyncio.sleep(20)
                        ctx = await asyncio.to_thread(_get_lightweight_context)
                        await ws.send(json.dumps({"type": "heartbeat", "context": ctx, "device": dev_info}))

                hb_task = asyncio.create_task(heartbeat_loop())
                try:
                    async for raw_msg in ws:
                        data = json.loads(raw_msg)
                        if data.get("type") == "rpc":
                            req_id = data.get("id") or ""
                            method = data.get("method", "")
                            params = data.get("params") or {}
                            payload = await asyncio.to_thread(_handle_rpc_sync, method, params, req_id)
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
