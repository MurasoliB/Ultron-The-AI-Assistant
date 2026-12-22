"""
screen_vision.py — Live Screen Perception, Window Context & Activity Awareness for ULTRON.

Gives ULTRON:
1. DPI-aware full laptop screen capture (all monitors) for multimodal AI vision.
2. Live foreground & visible desktop window enumeration (Z-ordered, ignoring ULTRON HUD overlays).
3. Rolling Activity Timeline tracking what the user has been working on across apps/tabs/files.
4. Optional Watch Mode ("always see my screen") with periodic change-aware visual observation.
5. Fast Windows native OCR fallback (`Windows.Media.Ocr`) when multimodal APIs are unreachable.
"""

from __future__ import annotations

import ctypes
import datetime
import io
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

try:
    from PIL import Image, ImageChops, ImageGrab, ImageStat
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False

try:
    import pyautogui
    PYAUTOGUI_AVAILABLE = True
except ImportError:
    PYAUTOGUI_AVAILABLE = False

try:
    import psutil
    PSUTIL_AVAILABLE = True
except ImportError:
    PSUTIL_AVAILABLE = False

if sys.platform == "win32":
    try:
        import win32con
        import win32gui
        import win32process
        WIN32_AVAILABLE = True
    except ImportError:
        WIN32_AVAILABLE = False
else:
    WIN32_AVAILABLE = False


# Windows / HUD titles that belong to ULTRON's own tiny overlays or wrappers
# so clicking the Mic eye doesn't hide what the user was actually working on.
_ULTRON_OVERLAY_TITLES = {
    "ULTRON Core",
    "ULTRON // SCREEN LASER OVERLAY",
    "ULTRON // SECURITY GATE",
}
_ULTRON_SELF_TITLES = _ULTRON_OVERLAY_TITLES | {
    "ULTRON AI Assistant",
    "ULTRON // ALWAYS-ON-TOP DOC AGENT",
    "ULTRON // CODE AGENT",
}
_IGNORED_SYSTEM_TITLES = {
    "",
    "Program Manager",
    "Windows Input Experience",
    "Microsoft Text Input Application",
    "Default IME",
    "MSCTFIME UI",
}
_IGNORED_PROCESSES = {
    "textinputhost.exe",
    "shellexperiencehost.exe",
    "searchhost.exe",
    "startmenuexperiencehost.exe",
    "lockapp.exe",
    "dwm.exe",
}

_DPI_INITIALIZED = False
_DWMWA_CLOAKED = 14

_PS_OCR_SCRIPT = r"""
param([string]$ImagePath)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Storage.FileAccessMode, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and
    $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

Function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}

$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($ImagePath)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$ocr = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $ocr) { exit 0 }
$result = Await ($ocr.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
Write-Output $result.Text
"""


def _ensure_dpi_aware() -> None:
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or sys.platform != "win32":
        return
    _DPI_INITIALIZED = True
    try:
        # Per-monitor DPI awareness v2 (-4), fallback to SetProcessDPIAware
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


@dataclass
class WindowInfo:
    hwnd: int
    title: str
    process_name: str
    pid: int
    rect: Tuple[int, int, int, int]  # (left, top, right, bottom)
    is_minimized: bool = False
    is_foreground: bool = False
    region: str = ""


@dataclass
class ActivityEntry:
    started_at: float
    last_seen_at: float
    process_name: str
    title: str
    category: str

    def format_line(self) -> str:
        start_dt = datetime.datetime.fromtimestamp(self.started_at).strftime("%H:%M:%S")
        dur = max(1, int(self.last_seen_at - self.started_at))
        dur_str = f"{dur // 60}m{dur % 60:02d}s" if dur >= 60 else f"{dur}s"
        short_title = self.title if len(self.title) <= 90 else self.title[:87] + "..."
        return f"- [{start_dt} | {dur_str}] ({self.category}) {self.process_name}: {short_title}"


def classify_activity(process_name: str, title: str) -> str:
    """Infer high-level user activity category from app name and window title."""
    proc = (process_name or "").lower()
    t = (title or "").lower()

    if "codetantra" in t:
        return "Coding Exam / CodeTantra"
    if any(k in proc for k in ("code.exe", "pycharm", "idea", "devenv", "sublime", "notepad++", "cursor", "antigravity")):
        return "Coding / Development"
    if any(k in proc for k in ("windowsterminal", "powershell", "cmd.exe", "conhost", "git-bash", "mintty", "wt.exe")):
        return "Terminal / CLI"
    if any(k in proc for k in ("chrome", "msedge", "brave", "firefox", "opera", "vivaldi")):
        if any(k in t for k in ("youtube", "netflix", "prime video", "spotify", "twitch")):
            return "Media / Video"
        if any(k in t for k in ("github", "stackoverflow", "localhost", "127.0.0.1", "docs", "mdn", "react", "python")):
            return "Web Dev / Research"
        if any(k in t for k in ("gmail", "outlook", "mail")):
            return "Email / Webmail"
        if "whatsapp" in t:
            return "Messaging / WhatsApp"
        return "Web Browsing"
    if any(k in proc for k in ("winword", "excel", "powerpnt", "acrobat", "acrord32", "foxit", "sumatra")) or any(
        ext in t for ext in (".pdf", ".docx", ".xlsx", ".pptx")
    ):
        return "Documents / Reading"
    if any(k in proc for k in ("whatsapp", "telegram", "discord", "slack", "teams")):
        return "Messaging / Communication"
    if proc == "explorer.exe":
        return "File Management"
    if any(k in proc for k in ("vlc", "wmplayer", "spotify", "photos", "video")):
        return "Media Playback"
    if any(k in t for k in ("visual studio code", "ultron", "jarvis")):
        return "Coding / Development"
    return "Desktop / Application"


def _is_window_cloaked(hwnd: int) -> bool:
    if sys.platform != "win32":
        return False
    try:
        cloaked = ctypes.c_int(0)
        res = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            ctypes.wintypes.HWND(hwnd),
            ctypes.c_uint(_DWMWA_CLOAKED),
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return res == 0 and cloaked.value != 0
    except Exception:
        return False


def _describe_region(rect: Tuple[int, int, int, int], screen_w: int, screen_h: int) -> str:
    left, top, right, bottom = rect
    w = max(0, right - left)
    h = max(0, bottom - top)
    if screen_w <= 0 or screen_h <= 0:
        return ""
    if w >= screen_w * 0.92 and h >= screen_h * 0.88:
        return "full screen"
    cx = (left + right) / 2.0
    if w <= screen_w * 0.62:
        if cx < screen_w * 0.42:
            return "left side"
        if cx > screen_w * 0.58:
            return "right side"
    return f"{w}x{h}"


def _get_process_name(pid: int) -> str:
    if not pid or not PSUTIL_AVAILABLE:
        return "unknown"
    try:
        return psutil.Process(pid).name()
    except Exception:
        return "unknown"


def _get_screen_dimensions() -> Tuple[int, int]:
    if sys.platform == "win32":
        try:
            _ensure_dpi_aware()
            return (
                ctypes.windll.user32.GetSystemMetrics(0),
                ctypes.windll.user32.GetSystemMetrics(1),
            )
        except Exception:
            pass
    return (1920, 1080)


def get_visible_windows(max_windows: int = 10) -> Tuple[Optional[WindowInfo], List[WindowInfo]]:
    """Return (foreground_window, z_ordered_visible_windows)."""
    if not WIN32_AVAILABLE:
        return None, []

    _ensure_dpi_aware()
    screen_w, screen_h = _get_screen_dimensions()
    fg_hwnd = 0
    try:
        fg_hwnd = win32gui.GetForegroundWindow()
    except Exception:
        fg_hwnd = 0

    windows: List[WindowInfo] = []
    fg_info: Optional[WindowInfo] = None

    def _enum_cb(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            if _is_window_cloaked(hwnd):
                return True
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            if not title or title in _IGNORED_SYSTEM_TITLES:
                return True
            is_minimized = bool(win32gui.IsIconic(hwnd))
            rect = win32gui.GetWindowRect(hwnd)
            w = rect[2] - rect[0]
            h = rect[3] - rect[1]
            if not is_minimized and (w < 80 or h < 50):
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            proc_name = _get_process_name(pid)
            if proc_name.lower() in _IGNORED_PROCESSES:
                return True

            info = WindowInfo(
                hwnd=hwnd,
                title=title,
                process_name=proc_name,
                pid=pid,
                rect=rect,
                is_minimized=is_minimized,
                is_foreground=(hwnd == fg_hwnd),
                region="minimized" if is_minimized else _describe_region(rect, screen_w, screen_h),
            )
            if hwnd == fg_hwnd:
                nonlocal fg_info
                fg_info = info
            if not is_minimized and title not in _ULTRON_OVERLAY_TITLES:
                windows.append(info)
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(_enum_cb, None)
    except Exception:
        pass

    return fg_info, windows[:max_windows]


def get_idle_seconds() -> Optional[float]:
    """Return seconds since last keyboard/mouse user input on Windows."""
    if sys.platform != "win32":
        return None
    try:
        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            millis = ctypes.windll.kernel32.GetTickCount() - lii.dwTime
            return max(0.0, millis / 1000.0)
    except Exception:
        pass
    return None


def get_focused_uia_details(timeout_sec: float = 0.6) -> Dict[str, str]:
    """
    Best-effort, tightly time-bounded UI Automation inspection of the focused control
    and active browser URL (if Chrome/Edge/Brave is focused).
    """
    result: Dict[str, str] = {}
    if sys.platform != "win32":
        return result

    done = threading.Event()

    def _probe():
        try:
            import uiautomation as auto
            with auto.UIAutomationInitializerInThread():
                ctrl = auto.GetFocusedControl()
                if ctrl:
                    name = (ctrl.Name or "").strip()
                    ctype = (ctrl.ControlTypeName or "").strip()
                    if name:
                        result["focused_control"] = f"{ctype}: {name[:100]}"
                    elif ctype:
                        result["focused_control"] = ctype

                fg = auto.GetForegroundControl()
                if fg:
                    cls = (fg.ClassName or "").strip()
                    if cls == "Chrome_WidgetWin_1":
                        # Try to locate address bar without deep recursive scan
                        edit = fg.EditControl(searchDepth=8)
                        if edit and edit.Exists(0, 0):
                            try:
                                val = edit.GetValuePattern().Value
                                if val and (
                                    "." in val
                                    or val.startswith(("http://", "https://", "localhost"))
                                ):
                                    result["browser_url"] = val[:240]
                            except Exception:
                                pass
        except Exception:
            pass
        finally:
            done.set()

    t = threading.Thread(target=_probe, daemon=True)
    t.start()
    done.wait(timeout_sec)
    return result


_REMOTE_CAPTURE_FN = None
_REMOTE_CONTEXT_FN = None


def set_remote_screen_provider(capture_fn=None, context_fn=None) -> None:
    """Register remote screen capture / context functions for Cloud Mode + Laptop Bridge."""
    global _REMOTE_CAPTURE_FN, _REMOTE_CONTEXT_FN
    _REMOTE_CAPTURE_FN = capture_fn
    _REMOTE_CONTEXT_FN = context_fn


def capture_screen(
    max_width: int = 1920,
    quality: int = 88,
    save_path: Optional[str] = None,
) -> Optional[Tuple[bytes, str, int, int]]:
    """
    Capture the entire laptop screen (all monitors if multi-display) as JPEG bytes.
    In Cloud Mode with Laptop Bridge connected, requests a live capture from the bridge.
    Returns (image_bytes, "image/jpeg", width, height) or None on failure.
    """
    if (sys.platform != "win32" or os.getenv("ULTRON_CLOUD_MODE", "0") == "1") and _REMOTE_CAPTURE_FN is not None:
        try:
            remote_res = _REMOTE_CAPTURE_FN()
            if remote_res:
                return remote_res
        except Exception as err:
            print(f"[ScreenVision] Remote capture failed: {err}")

    _ensure_dpi_aware()
    img = None
    if PIL_AVAILABLE:
        try:
            img = ImageGrab.grab(all_screens=True)
        except Exception:
            try:
                img = ImageGrab.grab()
            except Exception:
                img = None

    if img is None and PYAUTOGUI_AVAILABLE:
        try:
            img = pyautogui.screenshot()
        except Exception:
            img = None

    if img is None:
        return None

    try:
        img = img.convert("RGB")
        orig_w, orig_h = img.size
        if max_width and orig_w > max_width:
            ratio = max_width / float(orig_w)
            new_h = max(1, int(orig_h * ratio))
            img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)

        out_w, out_h = img.size
        if save_path:
            os.makedirs(os.path.dirname(os.path.abspath(save_path)), exist_ok=True)
            img.save(save_path, format="PNG")

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue(), "image/jpeg", out_w, out_h
    except Exception as e:
        print(f"[ScreenVision] Screen capture failed: {e}")
        return None


def extract_screen_text_ocr(
    image_bytes: Optional[bytes] = None,
    timeout_sec: float = 8.0,
) -> str:
    """
    Local Windows Native OCR fallback (`Windows.Media.Ocr`).
    Extracts visible on-screen text with zero internet/API calls.
    """
    if sys.platform != "win32" or not PIL_AVAILABLE:
        return ""

    tmp_img = None
    tmp_ps = None
    try:
        if image_bytes is None:
            captured = capture_screen(max_width=1920, quality=92)
            if not captured:
                return ""
            image_bytes = captured[0]

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            tmp_img = f.name
        Image.open(io.BytesIO(image_bytes)).save(tmp_img, format="PNG")

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".ps1", encoding="utf-8", delete=False
        ) as pf:
            tmp_ps = pf.name
            pf.write(_PS_OCR_SCRIPT)

        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                tmp_ps,
                tmp_img,
            ],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        text = (proc.stdout or "").strip()
        if len(text) > 3500:
            text = text[:3500] + "\n...[OCR truncated]"
        return text
    except Exception as e:
        print(f"[ScreenVision] OCR fallback failed: {e}")
        return ""
    finally:
        for path in (tmp_img, tmp_ps):
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except Exception:
                    pass


# Explicit requests to inspect or interpret the screen / current visual work
_SCREEN_VISION_RE = re.compile(
    r"(?:"
    r"\b(?:on\s+(?:my|the)\s+screen|on\s+screen|on\s+my\s+laptop|on\s+laptop|"
    r"my\s+screen|the\s+screen|in\s+front\s+of\s+me|right\s+now\s+on)\b"
    r"|\b(?:look\s+at|see|watch|scan|read|inspect|analyze|check|describe|summarize|explain)\s+"
    r"(?:my\s+|the\s+)?(?:screen|display|monitor|desktop|window|page|code|error|output|terminal|this|that)\b"
    r"|\bwhat\s+(?:am\s+i|i\s+am|i'm)\s+(?:doing|working\s+on|looking\s+at|watching|reading|coding|typing|building)\b"
    r"|\bwhat(?:'s|\s+is)\s+(?:on\s+(?:my|the)\s+screen|happening\s+(?:here|on\s+screen)|"
    r"this\s+(?:error|bug|issue|problem|warning|message|output|code|page|window|image|diagram)|"
    r"shown\s+here|wrong(?:\s+(?:here|with\s+this))?)\b"
    r"|\bwhat\s+(?:windows|apps|tabs|programs)\s+(?:are|do\s+i\s+have)\s+open\b"
    r"|\b(?:can\s+you\s+see|do\s+you\s+see|see\s+what\s+i(?:'m|\s+am)|understand\s+what\s+i(?:'m|\s+am))\b"
    r"|\b(?:fix|debug|solve|answer|help\s+(?:me\s+)?with)\s+(?:this|that)\s*"
    r"(?:error|bug|issue|problem|code|question|warning|crash|exception)?\b"
    r"|\b(?:click|tap|double\s+click|right\s+click|move\s+(?:the\s+)?(?:mouse|cursor)|hover\s+over|point\s+to)\b"
    r")",
    re.IGNORECASE,
)

# Commands that look like file/folder actions or pure OS commands that do NOT need screen pixels
_NON_VISUAL_COMMAND_RE = re.compile(
    r"^(?:take\s+a?\s*screenshot|capture\s+screen|save\s+screenshot|"
    r"set\s+volume|mute|unmute|lock\s+(?:screen|pc|computer)|"
    r"shutdown|restart|sleep|battery|ram\s+usage|cpu\s+usage)\b",
    re.IGNORECASE,
)


def should_attach_screen(message: str, watch_enabled: bool = False) -> bool:
    """
    Decide whether ULTRON should attach a live full-screen capture to this request.
    Always True when Watch Mode is enabled (unless it's a pure screenshot-save command).
    Otherwise True when the prompt references the screen, current activity, or visual context.
    """
    text = (message or "").strip()
    if not text:
        return False
    if _NON_VISUAL_COMMAND_RE.match(text):
        return False
    if watch_enabled:
        return True
    return bool(_SCREEN_VISION_RE.search(text))


class ScreenObserver:
    """
    Lightweight continuous background observer that maintains real-time awareness
    of active applications, visible desktop windows, and user workflow timeline.
    """

    def __init__(self, poll_interval: float = 2.0, max_timeline: int = 15):
        self.poll_interval = poll_interval
        self._lock = threading.RLock()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._watch_enabled = os.getenv("ULTRON_ALWAYS_SEE_SCREEN", "0").strip() in (
            "1", "true", "yes", "on"
        )
        self._timeline: deque[ActivityEntry] = deque(maxlen=max_timeline)
        self._last_user_app: str = ""
        self._last_user_title: str = ""
        self._last_user_category: str = ""
        self._visible_windows: List[WindowInfo] = []
        self._last_frame_sig: Optional[bytes] = None
        self._last_screen_change_at: float = 0.0
        self._visual_notes: deque[str] = deque(maxlen=5)

    @property
    def watch_enabled(self) -> bool:
        with self._lock:
            return self._watch_enabled

    def set_watch_mode(self, enabled: bool) -> bool:
        with self._lock:
            self._watch_enabled = bool(enabled)
            return self._watch_enabled

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._thread = threading.Thread(
                target=self._loop, name="UltronScreenObserver", daemon=True
            )
            self._thread.start()
        # Take an initial synchronous poll so context is populated immediately
        self.poll_once()

    def stop(self) -> None:
        with self._lock:
            self._running = False

    def _loop(self) -> None:
        while True:
            with self._lock:
                if not self._running:
                    break
                watch = self._watch_enabled
            try:
                self.poll_once(check_visual_diff=watch)
            except Exception:
                pass
            time.sleep(self.poll_interval)

    def poll_once(self, check_visual_diff: bool = False) -> None:
        now = time.time()
        fg_info, visible = get_visible_windows(max_windows=10)

        with self._lock:
            self._visible_windows = visible
            # Choose active user window, skipping ULTRON's own floating eye/overlays
            active = None
            if fg_info and fg_info.title not in _ULTRON_SELF_TITLES:
                active = fg_info
            elif visible:
                for win in visible:
                    if win.title not in _ULTRON_SELF_TITLES:
                        active = win
                        break

            if active:
                category = classify_activity(active.process_name, active.title)
                self._last_user_app = active.process_name
                self._last_user_title = active.title
                self._last_user_category = category

                if (
                    self._timeline
                    and self._timeline[-1].process_name == active.process_name
                    and self._timeline[-1].title == active.title
                ):
                    self._timeline[-1].last_seen_at = now
                else:
                    self._timeline.append(
                        ActivityEntry(
                            started_at=now,
                            last_seen_at=now,
                            process_name=active.process_name,
                            title=active.title,
                            category=category,
                        )
                    )

        if check_visual_diff and PIL_AVAILABLE:
            self._detect_screen_change(now)

    def _detect_screen_change(self, now: float) -> None:
        try:
            _ensure_dpi_aware()
            img = ImageGrab.grab(all_screens=True).resize((96, 54)).convert("L")
            sig = img.tobytes()
            with self._lock:
                if self._last_frame_sig is not None:
                    prev = Image.frombytes("L", (96, 54), self._last_frame_sig)
                    diff = ImageChops.difference(prev, img)
                    mean_diff = ImageStat.Stat(diff).mean[0]
                    if mean_diff > 6.5:
                        self._last_screen_change_at = now
                self._last_frame_sig = sig
        except Exception:
            pass

    def build_context_block(self, include_uia: bool = True) -> str:
        """
        Return a structured summary of what is currently on the laptop screen
        and what the user has been doing recently.
        """
        if (sys.platform != "win32" or os.getenv("ULTRON_CLOUD_MODE", "0") == "1") and _REMOTE_CONTEXT_FN is not None:
            try:
                remote_ctx = _REMOTE_CONTEXT_FN()
                if remote_ctx:
                    return remote_ctx
            except Exception:
                pass

        # Refresh live window list quickly so context is always up to the millisecond
        self.poll_once(check_visual_diff=False)

        lines = ["[LIVE LAPTOP SCREEN & USER ACTIVITY]"]
        with self._lock:
            app = self._last_user_app
            title = self._last_user_title
            category = self._last_user_category
            visible = list(self._visible_windows)
            timeline = list(self._timeline)
            watch = self._watch_enabled

        if app or title:
            lines.append(f"Active User App: {app} — \"{title}\"")
            lines.append(f"Current Activity: {category}")
        else:
            lines.append("Active User App: Desktop / Unknown")

        lines.append(f"Screen Vision Watch Mode: {'ON (seeing every turn)' if watch else 'AUTO (sees screen on request)'}")

        idle = get_idle_seconds()
        if idle is not None:
            if idle < 5:
                lines.append("User Input State: Actively interacting right now")
            elif idle < 60:
                lines.append(f"User Input State: Active ({int(idle)}s since last key/mouse)")
            else:
                lines.append(f"User Input State: Idle for {int(idle // 60)}m {int(idle % 60)}s")

        if include_uia:
            uia = get_focused_uia_details(timeout_sec=0.45)
            if uia.get("browser_url"):
                lines.append(f"Active Browser URL: {uia['browser_url']}")
            if uia.get("focused_control"):
                lines.append(f"Focused UI Element: {uia['focused_control']}")

        if visible:
            lines.append("Visible Windows on Screen (top to bottom):")
            shown = 0
            for win in visible:
                if win.title in _ULTRON_OVERLAY_TITLES:
                    continue
                pos = f" [{win.region}]" if win.region else ""
                short_t = win.title if len(win.title) <= 85 else win.title[:82] + "..."
                lines.append(f"- {win.process_name}: \"{short_t}\"{pos}")
                shown += 1
                if shown >= 8:
                    break

        if len(timeline) > 1:
            lines.append("Recent Activity Timeline (newest last):")
            for entry in timeline[-6:]:
                lines.append(entry.format_line())

        return "\n".join(lines)

    def get_status_summary(self) -> str:
        self.poll_once(check_visual_diff=False)
        with self._lock:
            mode = "ACTIVE (Continuous Watch)" if self._watch_enabled else "AUTO (On-Demand Vision + Live Activity)"
            app = self._last_user_app or "Desktop"
            title = self._last_user_title or "No active window detected"
            cat = self._last_user_category or "Desktop"
            win_count = len(self._visible_windows)
        return (
            f"Screen Vision Mode: {mode}. "
            f"Active Window: {app} ({title}). "
            f"Detected Activity: {cat}. "
            f"Visible windows tracked: {win_count}."
        )


screen_observer = ScreenObserver()


def start_screen_observer() -> ScreenObserver:
    """Start the global background screen & activity observer safely."""
    screen_observer.start()
    return screen_observer
