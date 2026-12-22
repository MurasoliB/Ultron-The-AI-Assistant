"""
cloud_mic.py — Always-On-Top Floating ULTRON Push-to-Talk Eye + Lightweight Laptop Bridge.

Combines in ONE low-memory process (~30 MB RAM):
1. Background WebSocket Laptop Bridge (`laptop_bridge.py`) so Cloud ULTRON can
   control mouse, tabs, apps, and live screen capture.
2. Draggable Always-On-Top Floating ULTRON Eye:
   - Press & HOLD Left-Click (>= 0.45s) -> records voice ONLY while held (no silent/noise triggers).
   - Release -> sends audio to Cloud ULTRON (/api/voice), executes any laptop action,
     and plays ULTRON's Cloud Edge-TTS voice reply via Windows MCI.
   - Drag (> 8px within 220ms) -> repositions the floating eye smoothly.
   - Right-click -> menu (Open Cloud HUD, Stop Audio, Exit).
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import json
import math
import os
import sys
import tempfile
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
    from PIL import Image, ImageDraw, ImageTk
    PIL_OK = True
except Exception:
    PIL_OK = False

load_dotenv()

_BASE_DIR = Path(__file__).resolve().parent
_POS_FILE = _BASE_DIR / "cloud_mic_pos.json"
_TRANSPARENT_KEY = "#010203"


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


def _play_mp3_bytes_winmm(mp3_bytes: bytes, stop_event: threading.Event) -> None:
    """Play MP3 bytes using Windows built-in winmm.dll (zero extra packages/RAM)."""
    if sys.platform != "win32" or not mp3_bytes:
        return
    tmp_path = None
    alias = f"ultron_tts_{int(time.time() * 1000)}"
    winmm = ctypes.windll.winmm
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
            tmp_path = f.name
            f.write(mp3_bytes)
        winmm.mciSendStringW(f'open "{tmp_path}" type mpegvideo alias {alias}', None, 0, None)
        winmm.mciSendStringW(f"play {alias}", None, 0, None)

        buf = ctypes.create_unicode_buffer(64)
        while not stop_event.is_set():
            winmm.mciSendStringW(f"status {alias} mode", buf, 64, None)
            mode = (buf.value or "").strip().lower()
            if mode not in ("playing", "seeking"):
                break
            time.sleep(0.1)
        winmm.mciSendStringW(f"stop {alias}", None, 0, None)
    except Exception as err:
        print(f"[CloudMic] Audio playback error: {err}")
    finally:
        try:
            winmm.mciSendStringW(f"close {alias}", None, 0, None)
        except Exception:
            pass
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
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
            # HF Private Space outer proxy uses Authorization; cloud_server reads token cleanly
            # when Space is Private or when session_token matches
            headers["Authorization"] = f"Bearer {self.hf_token}"
        if self.session_token and not self.hf_token:
            headers["Authorization"] = f"Bearer {self.session_token}"

        # If Space is Private AND password-gated, login cookie/header:
        # Note: if HF_TOKEN is in Authorization, pass session_token in X-Ultron-Token or retry login
        if self.session_token and self.hf_token:
            headers["X-Ultron-Token"] = self.session_token

        resp = requests.post(
            f"{self.base_url}/api/voice",
            headers=headers,
            files={"audio": ("ptt.wav", wav_bytes, "audio/wav")},
            data={"provider": "auto", "speak": "true", "voice_profile": "core"},
            timeout=45,
        )
        if resp.status_code == 401 and self.password:
            self.session_token = ""
            self.ensure_login()
            if self.session_token:
                headers["Authorization"] = f"Bearer {self.session_token}"
                resp = requests.post(
                    f"{self.base_url}/api/voice",
                    headers=headers,
                    files={"audio": ("ptt.wav", wav_bytes, "audio/wav")},
                    data={"provider": "auto", "speak": "true", "voice_profile": "core"},
                    timeout=45,
                )
        resp.raise_for_status()
        return resp.json()


class FloatingCloudMic:
    SIZE = 116

    def __init__(self):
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

        self._avatar_photo = self._load_circular_avatar(54)

        self.state = "IDLE"  # IDLE | RECORDING | THINKING | SPEAKING
        self._tick = 0.0
        self._press_time = 0.0
        self._press_root_x = 0
        self._press_root_y = 0
        self._win_start_x = 0
        self._win_start_y = 0
        self._is_dragging = False
        self._rec_active = False
        self._rec_frames: list[bytes] = []
        self._rec_thread: threading.Thread | None = None
        self._audio_stop = threading.Event()
        self._pill_win: tk.Toplevel | None = None

        self.menu = tk.Menu(
            self.root,
            tearoff=0,
            bg="#0d0e12",
            fg="#ef3340",
            activebackground="#ef3340",
            activeforeground="#ffffff",
            font=("Consolas", 9, "bold"),
        )
        self.menu.add_command(label="HOLD LEFT-CLICK TO SPEAK", state="disabled")
        self.menu.add_separator()
        self.menu.add_command(label="OPEN CLOUD HUD", command=lambda: webbrowser.open(self.cloud.base_url))
        self.menu.add_command(label="STOP AUDIO", command=self._stop_audio)
        self.menu.add_separator()
        self.menu.add_command(label="EXIT", command=self._exit)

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

    def _stop_audio(self):
        self._audio_stop.set()
        if self.state == "SPEAKING":
            self.state = "IDLE"

    def _exit(self):
        self._rec_active = False
        self._audio_stop.set()
        self.root.destroy()

    def _show_pill(self, text: str, duration_ms: int = 3500):
        def _do():
            try:
                if self._pill_win and self._pill_win.winfo_exists():
                    self._pill_win.destroy()
            except Exception:
                pass
            if not text:
                return
            win = tk.Toplevel(self.root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.configure(bg="#0a0e17")
            lbl = tk.Label(
                win,
                text=text[:110],
                bg="#0a0e17",
                fg="#e6eefb",
                font=("Consolas", 9),
                padx=10,
                pady=5,
                bd=1,
                relief="solid",
            )
            lbl.pack()
            rx = self.root.winfo_x() + self.SIZE + 8
            ry = self.root.winfo_y() + 20
            win.geometry(f"+{rx}+{ry}")
            self._pill_win = win
            win.after(duration_ms, lambda: win.destroy() if win.winfo_exists() else None)
        self.root.after(0, _do)

    def _on_press(self, event):
        self._stop_audio()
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
            # Cancel recording when user intended to drag the button
            self._rec_active = False
            self.state = "IDLE"
        if self._is_dragging:
            self.root.geometry(f"+{self._win_start_x + dx}+{self._win_start_y + dy}")

    def _on_release(self, event):
        if self._is_dragging:
            _save_pos(self.root.winfo_x(), self.root.winfo_y())
            self._is_dragging = False
            return

        held_sec = time.time() - self._press_time
        self._rec_active = False
        if held_sec < 0.45:
            self.state = "IDLE"
            self._show_pill("Hold button while speaking", 1600)
            return

        self.state = "THINKING"
        threading.Thread(target=self._process_recorded_audio, daemon=True).start()

    def _start_recording(self):
        self._rec_frames = []
        self._rec_active = True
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
                while self._rec_active:
                    data = stream.read(1024, exception_on_overflow=False)
                    self._rec_frames.append(data)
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

        self._rec_thread = threading.Thread(target=_rec, daemon=True)
        self._rec_thread.start()

    def _process_recorded_audio(self):
        if self._rec_thread:
            self._rec_thread.join(timeout=1.0)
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
                self._show_pill("No speech detected", 1800)
                return

            self._show_pill(f"You: {transcript}\nUltron: {reply}", 4500)
            audio_b64 = res.get("audio_b64")
            if audio_b64:
                self.state = "SPEAKING"
                self._audio_stop.clear()
                _play_mp3_bytes_winmm(base64.b64decode(audio_b64), self._audio_stop)
        except Exception as err:
            print(f"[CloudMic] Cloud voice error: {err}")
            self._show_pill("Cloud connection error", 2500)
        finally:
            if self.state != "IDLE":
                self.state = "IDLE"

    def _load_circular_avatar(self, diameter: int):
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
                    # Darken slightly so holographic reticle shines cleanly
                    bg = Image.new("RGBA", (diameter, diameter), (8, 12, 22, 255))
                    blended = Image.blend(bg, img, 0.72)
                    blended.putalpha(mask)
                    return ImageTk.PhotoImage(blended)
                except Exception:
                    pass
        return None

    def _animate(self):
        self._tick += 0.1
        c = self.canvas
        c.delete("all")
        cx = cy = self.SIZE // 2

        palette = {
            "IDLE": "#ef3340",
            "RECORDING": "#00ff88",
            "THINKING": "#ffaa00",
            "SPEAKING": "#ff6b1a",
        }
        col = palette.get(self.state, "#ef3340")
        speed = 2.6 if self.state != "IDLE" else 1.0
        pulse = 2.5 * math.sin(self._tick * speed)

        # Outer dark armored housing + glow border
        c.create_oval(5, 5, self.SIZE - 5, self.SIZE - 5, fill="#060911", outline=col, width=2.5)
        c.create_oval(10, 10, self.SIZE - 10, self.SIZE - 10, fill="", outline="#0f1b2e", width=2)

        # 24 radial telemetry ticks
        for i in range(24):
            ang = math.radians(i * 15 + self._tick * 10)
            r_in = 42
            r_out = 48 if i % 3 == 0 else 45
            tick_col = col if (i % 6 == 0 or self.state == "RECORDING") else "#1d3354"
            c.create_line(
                cx + math.cos(ang) * r_in,
                cy + math.sin(ang) * r_in,
                cx + math.cos(ang) * r_out,
                cy + math.sin(ang) * r_out,
                fill=tick_col,
                width=2 if i % 3 == 0 else 1,
            )

        # Counter-rotating segmented armored arcs
        a1 = (self._tick * 40 * speed) % 360
        for offset in (0, 90, 180, 270):
            c.create_arc(
                14, 14, self.SIZE - 14, self.SIZE - 14,
                start=a1 + offset, extent=52,
                style="arc", outline=col, width=2.5,
            )
        a2 = (-self._tick * 55 * speed) % 360
        for offset in (0, 120, 240):
            c.create_arc(
                21, 21, self.SIZE - 21, self.SIZE - 21,
                start=a2 + offset, extent=70,
                style="arc", outline="#00d4ff", width=1.8,
            )

        # Circular Ultron theme image core
        if self._avatar_photo is not None:
            c.create_image(cx, cy, image=self._avatar_photo)

        # Pulsing targeting ring + glowing central optic
        r = 28 + pulse
        c.create_oval(cx - r, cy - r, cx + r, cy + r, fill="", outline=col, width=1.8)
        c.create_oval(cx - 8, cy - 8, cx + 8, cy + 8, fill=col, outline="#ffffff", width=1)
        c.create_oval(cx - 3, cy - 3, cx + 3, cy + 3, fill="#ffffff", outline="")

        self.root.after(35, self._animate)

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    FloatingCloudMic().run()
