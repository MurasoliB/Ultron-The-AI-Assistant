"""Lightweight authenticated HTTP reverse proxy for Ollama on Hugging Face Spaces."""

import hmac
import json
import os
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OLLAMA_BASE = "http://127.0.0.1:11434"
PORT = int(os.getenv("PORT", "7860"))
TOKEN = (os.getenv("OLLAMA_API_KEY") or "").strip()
DEFAULT_MODEL = (os.getenv("OLLAMA_MODEL") or "qwen2.5:1.5b").strip()


class OllamaProxy(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print("[OllamaProxy]", fmt % args, flush=True)

    def _send_json(self, code: int, data: dict):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self) -> bool:
        if not TOKEN:
            return True
        auth = (self.headers.get("Authorization") or "").strip()
        supplied = auth[7:].strip() if auth.lower().startswith("bearer ") else auth
        if not supplied:
            supplied = (self.headers.get("X-Ollama-Key") or "").strip()
        return hmac.compare_digest(supplied, TOKEN)

    def do_GET(self):
        if self.path in ("/", "/health"):
            ready = False
            models = []
            try:
                with urllib.request.urlopen(f"{OLLAMA_BASE}/api/tags", timeout=3) as r:
                    d = json.loads(r.read().decode("utf-8"))
                    models = [m.get("name") for m in (d.get("models") or [])]
                    ready = DEFAULT_MODEL in models or any(DEFAULT_MODEL.split(":")[0] in str(m) for m in models)
            except Exception:
                pass
            self._send_json(200, {"status": "online", "default_model": DEFAULT_MODEL, "model_ready": ready, "models": models})
            return

        if not self._check_auth():
            self._send_json(401, {"error": "Unauthorized"})
            return
        self._forward("GET")

    def do_POST(self):
        if not self._check_auth():
            self._send_json(401, {"error": "Unauthorized"})
            return
        self._forward("POST")

    def _forward(self, method: str):
        if not self.path.startswith(("/api/", "/v1/")):
            self._send_json(404, {"error": "Not found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else None
        req = urllib.request.Request(
            f"{OLLAMA_BASE}{self.path}",
            data=body,
            headers={"Content-Type": self.headers.get("Content-Type") or "application/json"},
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                raw = resp.read()
                self.send_response(resp.status)
                self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        except urllib.error.HTTPError as e:
            raw = e.read()
            self.send_response(e.code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except Exception as e:
            self._send_json(502, {"error": str(e)})


if __name__ == "__main__":
    print(f"[OllamaProxy] Listening on 0.0.0.0:{PORT} (model={DEFAULT_MODEL}, auth={'ON' if TOKEN else 'OFF'})", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), OllamaProxy).serve_forever()
