"""
cloud_mic.py — Always-On-Top Floating ULTRON Push-to-Talk Eye + Lightweight Laptop Bridge.

Combines in ONE low-memory process (~30 MB RAM):
1. Background WebSocket Laptop Bridge (`laptop_bridge.py`) so Cloud ULTRON can
   control mouse, tabs, apps, and live screen capture.
2. Draggable Always-On-Top Floating ULTRON Eye:
   - Press & HOLD Left-Click (>= 0.45s) -> records voice while held, plus a 300ms
     post-release tail buffer so final words are never clipped.
   - Release -> sends complete WAV to Cloud ULTRON (/api/voice) with speak="false",
     and displays the text reply in a sleek dark-glass floating card with Copy/Dismiss
     (no laptop TTS synthesis/playback so slow laptops never hang).
   - Drag (> 8px within 350ms) -> repositions the floating eye smoothly.
   - Right-click -> menu (Open Cloud HUD, Dismiss Reply Card, Exit).
"""

from __future__ import annotations

import asyncio
import ctypes
import io
import json
import math
import os
import sys
import threading
import time
import tkinter as tk
import wave
import webbrowser
from pathlib import Path

import pyaudio
import requests
from dotenv import load_dotenv

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageTk

    PIL_OK = True
except Exception:
    PIL_OK = False

load_dotenv()

_BASE_DIR = Path(__file__).resolve().parent
_POS_FILE = _BASE_DIR / "cloud_mic_pos.json"
_TRANSPARENT_KEY = "#010203"
_TAIL_BUFFER_SEC = 0.30


def _enable_high_dpi() -> None:
    """Enable crisp high-DPI rendering on Windows before creating Tk root."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _load_pos() -> tuple[int, int]:
    try:
        data = json.loads(_POS_FILE.read_text(encoding="utf-8"))
        return int(data.get("x", 40)), int(data.get("y", 220))
    except Exception:
        return 40, 220


def _save_pos(x: int, y: int) -> None:
    try:
        _POS_FILE.write_text(json.dumps({"x": int(x), "y": int(y)}), encoding="utf-8")
    except Exception:
        pass


class CloudClient:
    def __init__(self):
        self.base_url = os.getenv("ULTRON_CLOUD_URL", "https://murasoli-ultron.hf.space").strip().rstrip("/")
        self.password = (os.getenv("ULTRON_BRIDGE_TOKEN") or os.getenv("ULTRON_CLOUD_PASSWORD") or "").strip()
        self.hf_token = (os.getenv("HF_TOKEN") or "").strip()
        self.session_token = ""

    def _headers(self) -> dict:
        h = {}
        if self.hf_token:
            h["Authorization"] = f"Bearer {self.hf_token}"
        elif self.session_token:
            h["Authorization"] = f"Bearer {self.session_token}"
        return h

    def ensure_login(self) -> None:
        if self.session_token or not self.password:
            return
        try:
            headers = {"Authorization": f"Bearer {self.hf_token}"} if self.hf_token else {}
            resp = requests.post(
                f"{self.base_url}/api/login",
                json={"password": self.password},
                headers=headers,
                timeout=10,
            )
            if resp.ok:
                self.session_token = resp.json().get("token", "")
        except Exception as err:
            print(f"[CloudMic] Login error: {err}")

    def send_voice_wav(self, wav_bytes: bytes) -> dict:
        self.ensure_login()
        headers = {}
        if self.hf_token:
            headers["Authorization"] = f"Bearer {self.hf_token}"
        if self.session_token and not self.hf_token:
            headers["Authorization"] = f"Bearer {self.session_token}"
        if self.session_token and self.hf_token:
            headers["X-Ultron-Token"] = self.session_token

        payload = {"provider": "auto", "speak": "false", "voice_profile": "core"}
        resp = requests.post(
            f"{self.base_url}/api/voice",
            headers=headers,
            files={"audio": ("ptt.wav", wav_bytes, "audio/wav")},
            data=payload,
            timeout=45,
        )
        if resp.status_code == 401 and self.password:
            self.session_token = ""
            self.ensure_login()
            if self.session_token:
                if self.hf_token:
                    headers["X-Ultron-Token"] = self.session_token
                else:
                    headers["Authorization"] = f"Bearer {self.session_token}"
                resp = requests.post(
                    f"{self.base_url}/api/voice",
                    headers=headers,
                    files={"audio": ("ptt.wav", wav_bytes, "audio/wav")},
                    data=payload,
                    timeout=45,
                )
        resp.raise_for_status()
        return resp.json()


class FloatingCloudMic:
    SIZE = 100
    _STATE_COLORS = {
        "IDLE": ("#ef3340", (239, 51, 64)),
        "RECORDING": ("#10b981", (16, 185, 129)),
        "THINKING": ("#f59e0b", (245, 158, 11)),
        "ERROR": ("#ef4444", (239, 68, 68)),
    }

    def __init__(self):
        _enable_high_dpi()
        self.cloud = CloudClient()
        self.root = tk.Tk()
        self.root.title("ULTRON Cloud Eye")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=_TRANSPARENT_KEY)
        if sys.platform == "win32":
            self.root.attributes("-transparentcolor", _TRANSPARENT_KEY)

        x, y = _load_pos()
        self.root.geometry(f"{self.SIZE}x{self.SIZE}+{x}+{y}")

        self.canvas = tk.Canvas(
            self.root,
            width=self.SIZE,
            height=self.SIZE,
            bg=_TRANSPARENT_KEY,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self.canvas.pack(fill="both", expand=True)

        self.state = "IDLE"  # IDLE | RECORDING | THINKING | ERROR
        self._tick = 0.0
        self._press_time = 0.0
        self._press_root_x = 0
        self._press_root_y = 0
        self._win_start_x = 0
        self._win_start_y = 0
        self._is_dragging = False

        # Per-session recording state to avoid race conditions with tail buffer
        self._rec_lock = threading.Lock()
        self._rec_session_id = 0
        self._rec_stop_event: threading.Event | None = None
        self._rec_frames: list[bytes] = []
        self._rec_thread: threading.Thread | None = None

        # Floating response card state
        self._card_win: tk.Toplevel | None = None
        self._card_after_id: str | None = None
        self._card_hovered = False

        # Pre-rendered high-DPI base layers
        self._avatar_rgba = self._load_circular_avatar_rgba(52)
        self._base_layers: dict[str, tuple[Image.Image, Image.Image]] = {}
        self._eye_photo: ImageTk.PhotoImage | None = None
        self._eye_item: int | None = None
        if PIL_OK:
            self._build_base_layers()
            self._eye_item = self.canvas.create_image(self.SIZE // 2, self.SIZE // 2, anchor="center")

        self.menu = tk.Menu(
            self.root,
            tearoff=0,
            bg="#0b0f19",
            fg="#e2e8f0",
            activebackground="#ef3340",
            activeforeground="#ffffff",
            relief="flat",
            bd=1,
            font=("Segoe UI", 9),
        )
        self.menu.add_command(label="Hold Left-Click to Speak", state="disabled")
        self.menu.add_separator()
        self.menu.add_command(label="Open Cloud HUD", command=lambda: webbrowser.open(self.cloud.base_url))
        self.menu.add_command(label="Dismiss Reply Card", command=self._dismiss_card)
        self.menu.add_separator()
        self.menu.add_command(label="Exit", command=self._exit)

        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_motion)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Button-3>", self._show_menu)

        # Start lightweight Laptop Bridge inside same process
        self._bridge_thread = threading.Thread(target=self._run_bridge_thread, daemon=True)
        self._bridge_thread.start()

        self._animate()
        self.root.after(1200, self._keep_topmost)

    def _run_bridge_thread(self):
        try:
            import laptop_bridge

            asyncio.run(laptop_bridge.run_bridge())
        except Exception as err:
            print(f"[CloudMic] Bridge stopped: {err}")

    def _keep_topmost(self):
        try:
            self.root.attributes("-topmost", True)
        except Exception:
            pass
        self.root.after(1500, self._keep_topmost)

    def _show_menu(self, event):
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    def _exit(self):
        with self._rec_lock:
            if self._rec_stop_event:
                self._rec_stop_event.set()
        self._dismiss_card()
        self.root.destroy()

    # ------------------------------------------------------------------
    # Sleek Dark Glass Floating Card
    # ------------------------------------------------------------------

    def _dismiss_card(self):
        if self._card_after_id is not None:
            try:
                self.root.after_cancel(self._card_after_id)
            except Exception:
                pass
            self._card_after_id = None
        try:
            if self._card_win and self._card_win.winfo_exists():
                self._card_win.destroy()
        except Exception:
            pass
        self._card_win = None

    def _schedule_card_dismiss(self, duration_ms: int):
        if self._card_after_id is not None:
            try:
                self.root.after_cancel(self._card_after_id)
            except Exception:
                pass
            self._card_after_id = None
        if duration_ms > 0:
            self._card_after_id = self.root.after(duration_ms, self._auto_dismiss_if_unhovered)

    def _auto_dismiss_if_unhovered(self):
        self._card_after_id = None
        if self._card_hovered:
            return
        self._dismiss_card()

    def _show_card(
        self,
        body_text: str,
        transcript: str = "",
        accent: str = "#10b981",
        title: str = "ULTRON",
        duration_ms: int = 12000,
        copyable: bool = True,
    ):
        def _do():
            self._dismiss_card()
            if not body_text and not transcript:
                return

            self._card_hovered = False
            win = tk.Toplevel(self.root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            if sys.platform == "win32":
                try:
                    win.attributes("-alpha", 0.96)
                except Exception:
                    pass

            # 1px crisp outer border frame
            win.configure(bg="#263248")
            outer = tk.Frame(win, bg="#0b0f19", padx=12, pady=10)
            outer.pack(fill="both", expand=True, padx=1, pady=1)

            # Header row
            header = tk.Frame(outer, bg="#0b0f19")
            header.pack(fill="x", pady=(0, 6))

            dot = tk.Label(header, text="●", bg="#0b0f19", fg=accent, font=("Segoe UI", 9))
            dot.pack(side="left", padx=(0, 6))

            title_lbl = tk.Label(
                header,
                text=title,
                bg="#0b0f19",
                fg="#e2e8f0",
                font=("Segoe UI", 9, "bold"),
            )
            title_lbl.pack(side="left")

            dismiss_btn = tk.Label(
                header,
                text="✕",
                bg="#0b0f19",
                fg="#94a3b8",
                font=("Segoe UI", 9, "bold"),
                padx=6,
                pady=1,
                cursor="hand2",
            )
            dismiss_btn.pack(side="right")
            dismiss_btn.bind("<Button-1>", lambda _e: self._dismiss_card())
            dismiss_btn.bind("<Enter>", lambda _e: dismiss_btn.configure(fg="#ffffff", bg="#ef4444"))
            dismiss_btn.bind("<Leave>", lambda _e: dismiss_btn.configure(fg="#94a3b8", bg="#0b0f19"))

            if copyable and body_text:
                copy_btn = tk.Label(
                    header,
                    text="Copy",
                    bg="#162033",
                    fg="#cbd5e1",
                    font=("Segoe UI", 8, "bold"),
                    padx=8,
                    pady=2,
                    cursor="hand2",
                )
                copy_btn.pack(side="right", padx=(0, 6))

                def _copy_reply(_e=None):
                    try:
                        self.root.clipboard_clear()
                        self.root.clipboard_append(body_text)
                        self.root.update_idletasks()
                        copy_btn.configure(text="Copied ✓", fg="#10b981", bg="#132a24")
                        win.after(
                            1400,
                            lambda: copy_btn.configure(text="Copy", fg="#cbd5e1", bg="#162033")
                            if win.winfo_exists()
                            else None,
                        )
                    except Exception:
                        pass

                copy_btn.bind("<Button-1>", _copy_reply)
                copy_btn.bind(
                    "<Enter>",
                    lambda _e: copy_btn.configure(bg="#22314d") if copy_btn.cget("text") == "Copy" else None,
                )
                copy_btn.bind(
                    "<Leave>",
                    lambda _e: copy_btn.configure(bg="#162033") if copy_btn.cget("text") == "Copy" else None,
                )

            # Subtle divider
            tk.Frame(outer, bg="#1a2438", height=1).pack(fill="x", pady=(0, 7))

            # Optional user transcript line
            if transcript:
                you_lbl = tk.Label(
                    outer,
                    text=f"You: {transcript}",
                    bg="#0b0f19",
                    fg="#94a3b8",
                    font=("Segoe UI", 9),
                    justify="left",
                    anchor="w",
                    wraplength=340,
                )
                you_lbl.pack(fill="x", pady=(0, 6))

            # Main reply text (auto-sized, scrollable if very long)
            if body_text:
                est_chars_per_line = 46
                line_count = 0
                for paragraph in body_text.splitlines() or [""]:
                    line_count += max(1, math.ceil(len(paragraph) / est_chars_per_line))
                vis_lines = max(1, min(14, line_count))

                txt = tk.Text(
                    outer,
                    width=44,
                    height=vis_lines,
                    bg="#0b0f19",
                    fg="#f8fafc",
                    font=("Segoe UI", 10),
                    wrap="word",
                    bd=0,
                    highlightthickness=0,
                    padx=0,
                    pady=0,
                    selectbackground="#2563eb",
                    selectforeground="#ffffff",
                    cursor="xterm",
                )
                txt.insert("1.0", body_text)
                txt.configure(state="disabled")
                txt.pack(fill="both", expand=True)

            # Hover pauses auto-dismiss
            def _on_enter(_e):
                self._card_hovered = True

            def _on_leave(_e):
                self._card_hovered = False
                self._schedule_card_dismiss(min(duration_ms, 5000))

            win.bind("<Enter>", _on_enter)
            win.bind("<Leave>", _on_leave)

            # Smart screen-aware placement next to the floating eye
            win.update_idletasks()
            cw = win.winfo_reqwidth()
            ch = win.winfo_reqheight()
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            ex = self.root.winfo_x()
            ey = self.root.winfo_y()

            rx = ex + self.SIZE + 12
            if rx + cw > sw - 12:
                rx = max(12, ex - cw - 12)
            ry = max(12, min(ey + 6, sh - ch - 16))
            win.geometry(f"+{rx}+{ry}")

            self._card_win = win
            self._schedule_card_dismiss(duration_ms)

        self.root.after(0, _do)

    # ------------------------------------------------------------------
    # Mouse / Push-to-Talk Interaction
    # ------------------------------------------------------------------

    def _on_press(self, event):
        self._press_time = time.time()
        self._press_root_x = event.x_root
        self._press_root_y = event.y_root
        self._win_start_x = self.root.winfo_x()
        self._win_start_y = self.root.winfo_y()
        self._is_dragging = False
        self._start_recording()

    def _on_motion(self, event):
        dx = event.x_root - self._press_root_x
        dy = event.y_root - self._press_root_y
        if not self._is_dragging and (abs(dx) > 8 or abs(dy) > 8) and (time.time() - self._press_time) < 0.35:
            self._is_dragging = True
            self._cancel_recording()
            self.state = "IDLE"
        if self._is_dragging:
            self.root.geometry(f"+{self._win_start_x + dx}+{self._win_start_y + dy}")

    def _on_release(self, _event):
        if self._is_dragging:
            _save_pos(self.root.winfo_x(), self.root.winfo_y())
            self._is_dragging = False
            return

        held_sec = time.time() - self._press_time
        if held_sec < 0.45:
            self._cancel_recording()
            self.state = "IDLE"
            self._show_card(
                "Hold the eye while speaking, then release.",
                accent="#f59e0b",
                title="PUSH TO TALK",
                duration_ms=2000,
                copyable=False,
            )
            return

        with self._rec_lock:
            sid = self._rec_session_id
            stop_ev = self._rec_stop_event
            rec_thread = self._rec_thread

        self.state = "THINKING"
        threading.Thread(
            target=self._process_recorded_audio,
            args=(sid, stop_ev, rec_thread),
            daemon=True,
        ).start()

    def _cancel_recording(self):
        with self._rec_lock:
            self._rec_session_id += 1
            if self._rec_stop_event:
                self._rec_stop_event.set()
            self._rec_frames = []

    def _start_recording(self):
        with self._rec_lock:
            if self._rec_stop_event:
                self._rec_stop_event.set()
            self._rec_session_id += 1
            sid = self._rec_session_id
            stop_ev = threading.Event()
            frames: list[bytes] = []
            self._rec_stop_event = stop_ev
            self._rec_frames = frames

        self.state = "RECORDING"

        def _rec():
            pa = None
            stream = None
            try:
                pa = pyaudio.PyAudio()
                stream = pa.open(
                    format=pyaudio.paInt16,
                    channels=1,
                    rate=16000,
                    input=True,
                    frames_per_buffer=1024,
                )
                while not stop_ev.is_set():
                    data = stream.read(1024, exception_on_overflow=False)
                    with self._rec_lock:
                        if sid != self._rec_session_id:
                            break
                        frames.append(data)
            except Exception as err:
                print(f"[CloudMic] Mic error: {err}")
            finally:
                try:
                    if stream:
                        stream.stop_stream()
                        stream.close()
                    if pa:
                        pa.terminate()
                except Exception:
                    pass

        t = threading.Thread(target=_rec, daemon=True)
        with self._rec_lock:
            self._rec_thread = t
        t.start()

    def _process_recorded_audio(
        self,
        sid: int,
        stop_ev: threading.Event | None,
        rec_thread: threading.Thread | None,
    ):
        # 300ms post-release tail buffer so the final syllables are captured cleanly
        time.sleep(_TAIL_BUFFER_SEC)

        if stop_ev is not None:
            stop_ev.set()
        if rec_thread is not None:
            rec_thread.join(timeout=1.5)

        with self._rec_lock:
            if sid != self._rec_session_id:
                return
            frames = list(self._rec_frames)
            self._rec_frames = []

        if not frames:
            self.state = "IDLE"
            return

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(b"".join(frames))
        wav_bytes = buf.getvalue()

        try:
            res = self.cloud.send_voice_wav(wav_bytes)
            transcript = (res.get("transcript") or "").strip()
            reply = (res.get("reply") or "").strip()
            if not transcript:
                self.state = "IDLE"
                self._show_card(
                    "No speech detected.",
                    accent="#f59e0b",
                    title="ULTRON",
                    duration_ms=2200,
                    copyable=False,
                )
                return

            self._show_card(
                reply or "(No reply)",
                transcript=transcript,
                accent="#10b981",
                title="ULTRON",
                duration_ms=14000,
                copyable=True,
            )
        except Exception as err:
            print(f"[CloudMic] Cloud voice error: {err}")
            self.state = "ERROR"
            self._show_card(
                f"Cloud connection error: {err}",
                accent="#ef4444",
                title="CONNECTION ERROR",
                duration_ms=4000,
                copyable=False,
            )
            time.sleep(1.2)
        finally:
            if self.state != "IDLE":
                self.state = "IDLE"

    # ------------------------------------------------------------------
    # High-DPI Supersampled Eye Rendering
    # ------------------------------------------------------------------

    def _load_circular_avatar_rgba(self, diameter: int):
        if not PIL_OK:
            return None
        for fname in ("ultron_theme2.jpg", "ultron_theme.jpg"):
            img_path = _BASE_DIR / fname
            if img_path.is_file():
                try:
                    img = Image.open(img_path).convert("RGBA").resize(
                        (diameter, diameter), Image.Resampling.LANCZOS
                    )
                    mask = Image.new("L", (diameter, diameter), 0)
                    ImageDraw.Draw(mask).ellipse((0, 0, diameter - 1, diameter - 1), fill=255)
                    bg = Image.new("RGBA", (diameter, diameter), (8, 12, 22, 255))
                    blended = Image.blend(bg, img, 0.72)
                    blended.putalpha(mask)
                    return blended
                except Exception:
                    pass
        return None

    def _build_base_layers(self):
        ss = 3
        s = self.SIZE * ss
        pad = 6 * ss

        # Crisp circular mask at 1x for clean transparent-key compositing
        mask_ss = Image.new("L", (s, s), 0)
        ImageDraw.Draw(mask_ss).ellipse((pad, pad, s - pad - 1, s - pad - 1), fill=255)
        mask_1x = mask_ss.resize((self.SIZE, self.SIZE), Image.Resampling.LANCZOS)

        for state_name, (_, rgb) in self._STATE_COLORS.items():
            # Dark glass disc
            disc = Image.new("RGBA", (s, s), (0, 0, 0, 0))
            d = ImageDraw.Draw(disc)
            d.ellipse((pad, pad, s - pad - 1, s - pad - 1), fill=(8, 12, 22, 255))

            # Subtle internal radial glow (clipped strictly inside the disc)
            glow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
            gd = ImageDraw.Draw(glow)
            ring_pad = pad + 5 * ss
            gd.ellipse(
                (ring_pad, ring_pad, s - ring_pad - 1, s - ring_pad - 1),
                outline=(*rgb, 115),
                width=7 * ss,
            )
            glow = glow.filter(ImageFilter.GaussianBlur(radius=5 * ss))
            disc = Image.alpha_composite(disc, glow)

            # Crisp metallic outer bezel & inner hairline ring
            bd = ImageDraw.Draw(disc)
            bd.ellipse((pad, pad, s - pad - 1, s - pad - 1), outline=(34, 46, 68, 255), width=2 * ss)
            inner_pad = pad + 9 * ss
            bd.ellipse(
                (inner_pad, inner_pad, s - inner_pad - 1, s - inner_pad - 1),
                outline=(22, 32, 50, 220),
                width=1 * ss,
            )

            base_1x = disc.resize((self.SIZE, self.SIZE), Image.Resampling.LANCZOS)
            if self._avatar_rgba is not None:
                aw, ah = self._avatar_rgba.size
                ax = (self.SIZE - aw) // 2
                ay = (self.SIZE - ah) // 2
                avatar_layer = Image.new("RGBA", (self.SIZE, self.SIZE), (0, 0, 0, 0))
                avatar_layer.paste(self._avatar_rgba, (ax, ay))
                base_1x = Image.alpha_composite(base_1x, avatar_layer)

            base_1x.putalpha(mask_1x)
            self._base_layers[state_name] = (base_1x, mask_1x)

    def _render_eye_frame(self):
        base_1x, mask_1x = self._base_layers[self.state]
        _, rgb = self._STATE_COLORS.get(self.state, self._STATE_COLORS["IDLE"])
        speed = 2.4 if self.state != "IDLE" else 0.9

        # 2x supersampled overlay for razor-sharp rotating arcs & optic core
        ss = 2
        s = self.SIZE * ss
        ov = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        od = ImageDraw.Draw(ov)

        # Rotating precision arcs
        arc_pad = 11 * ss
        a1 = (self._tick * 42 * speed) % 360
        for off in (0, 120, 240):
            od.arc(
                (arc_pad, arc_pad, s - arc_pad - 1, s - arc_pad - 1),
                start=a1 + off,
                end=a1 + off + 64,
                fill=(*rgb, 235),
                width=2 * ss,
            )

        arc_pad2 = 16 * ss
        a2 = (-self._tick * 58 * speed) % 360
        for off in (0, 180):
            od.arc(
                (arc_pad2, arc_pad2, s - arc_pad2 - 1, s - arc_pad2 - 1),
                start=a2 + off,
                end=a2 + off + 85,
                fill=(56, 189, 248, 170),
                width=max(2, int(1.5 * ss)),
            )

        # Subtle breathing targeting ring + glowing optic center
        cx = cy = s // 2
        pulse = 2.0 * ss * math.sin(self._tick * speed * 1.4)
        r = 27 * ss + pulse
        od.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(*rgb, 190), width=max(2, int(1.5 * ss)))

        core_r = 6 * ss
        od.ellipse((cx - core_r, cy - core_r, cx + core_r, cy + core_r), fill=(*rgb, 240), outline=(255, 255, 255, 220), width=ss)
        dot_r = 2 * ss
        od.ellipse((cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r), fill=(255, 255, 255, 255))

        ov_1x = ov.resize((self.SIZE, self.SIZE), Image.Resampling.LANCZOS)
        composed = Image.alpha_composite(base_1x, ov_1x)

        # Paste onto transparent-key RGB canvas using crisp disc mask (zero fringe)
        rgb_canvas = Image.new("RGB", (self.SIZE, self.SIZE), _TRANSPARENT_KEY)
        rgb_canvas.paste(composed, (0, 0), mask_1x)
        return ImageTk.PhotoImage(rgb_canvas)

    def _animate(self):
        self._tick += 0.1
        if PIL_OK and self._eye_item is not None:
            self._eye_photo = self._render_eye_frame()
            self.canvas.itemconfigure(self._eye_item, image=self._eye_photo)
        else:
            # Minimal fallback if Pillow is unavailable
            c = self.canvas
            c.delete("all")
            col, _ = self._STATE_COLORS.get(self.state, self._STATE_COLORS["IDLE"])
            c.create_oval(8, 8, self.SIZE - 8, self.SIZE - 8, fill="#080c15", outline=col, width=2)
            c.create_oval(42, 42, 58, 58, fill=col, outline="#ffffff", width=1)

        self.root.after(50, self._animate)

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    FloatingCloudMic().run()
