"""
ultron_modules.py — Cloud-Native Autonomous Suite for ULTRON.

Implements the flagship modular capabilities inspired by open-source Ultron
architectures — running 100% with Python stdlib + existing lightweight packages
(ZERO extra installs on the user's laptop):

1. Project Chronos: Persistent reminders, timers & proactive session insights.
2. Drone Swarm: Parallel multi-perspective AI research & synthesis.
3. Cloud Watchtower & Network Auditor: URL uptime, latency, TLS expiry & HTTP security headers.
4. Weather Report: Live zero-key weather via wttr.in.
5. Git Sentinel: Live GitHub repository & Actions status checker.
6. Macro Protocol: Named multi-step automation workflows.
7. Meeting Scribe: Structured transcript -> decisions & action items summarizer.
8. Workspace Recall: Persistent quick snippets & notes.
"""

from __future__ import annotations

import ast
import concurrent.futures
import datetime
import json
import math
import os
import re
import socket
import sqlite3
import ssl
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import quote, urlparse

import requests

_DB_PATH = Path(os.getenv("ULTRON_MEMORY_DB", Path(__file__).resolve().parent / "memory" / "cerebro.db"))
_PLUGINS_DIR = Path(__file__).resolve().parent / "plugins"
_lock = threading.RLock()


class UltronSuite:
    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path) if db_path else _DB_PATH
        self._session_started_at = time.time()
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _ensure_schema(self) -> None:
        with _lock:
            with closing(self._connect()) as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS reminders (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        text TEXT NOT NULL,
                        due_at REAL NOT NULL,
                        done INTEGER NOT NULL DEFAULT 0,
                        created_at REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS macros (
                        name TEXT PRIMARY KEY,
                        steps_json TEXT NOT NULL,
                        description TEXT NOT NULL DEFAULT '',
                        updated_at REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS snippets (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        title TEXT NOT NULL,
                        content TEXT NOT NULL,
                        tag TEXT NOT NULL DEFAULT 'general',
                        created_at REAL NOT NULL
                    );
                    """
                )
                # Seed helpful default macros once
                count = conn.execute("SELECT COUNT(*) FROM macros").fetchone()[0]
                if count == 0:
                    now = time.time()
                    defaults = [
                        (
                            "morning_briefing",
                            json.dumps(["weather", "github status", "list reminders"]),
                            "Weather, GitHub status, and active reminders",
                            now,
                        ),
                        (
                            "system_check",
                            json.dumps(["show system status", "screen vision status"]),
                            "CPU/RAM telemetry and screen vision state",
                            now,
                        ),
                    ]
                    conn.executemany(
                        "INSERT OR IGNORE INTO macros (name, steps_json, description, updated_at) VALUES (?, ?, ?, ?)",
                        defaults,
                    )
                conn.commit()

    # ------------------------------------------------------------------
    # 1. PROJECT CHRONOS — Reminders, Timers & Proactive Insights
    # ------------------------------------------------------------------
    def add_reminder(self, text: str, minutes: float = 15.0) -> Dict:
        clean = (text or "").strip()
        if not clean:
            raise ValueError("Reminder text cannot be empty.")
        try:
            mins = float(minutes)
        except (TypeError, ValueError) as err:
            raise ValueError("Minutes must be a valid number.") from err
        if not math.isfinite(mins):
            raise ValueError("Minutes must be a finite number.")
        now = time.time()
        due_at = now + max(0.5, mins) * 60.0
        with _lock:
            with closing(self._connect()) as conn:
                cur = conn.execute(
                    "INSERT INTO reminders (text, due_at, done, created_at) VALUES (?, ?, 0, ?)",
                    (clean, due_at, now),
                )
                conn.commit()
                rid = cur.lastrowid
        return {
            "id": rid,
            "text": clean,
            "due_at": due_at,
            "due_iso": datetime.datetime.fromtimestamp(due_at).strftime("%Y-%m-%d %H:%M"),
            "done": False,
        }

    def list_reminders(self, include_done: bool = False) -> List[Dict]:
        now = time.time()
        with _lock:
            with closing(self._connect()) as conn:
                if include_done:
                    rows = conn.execute("SELECT * FROM reminders ORDER BY due_at ASC").fetchall()
                else:
                    rows = conn.execute("SELECT * FROM reminders WHERE done = 0 ORDER BY due_at ASC").fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["done"] = bool(item["done"])
            item["overdue"] = (not item["done"]) and (item["due_at"] <= now)
            item["remaining_min"] = round((item["due_at"] - now) / 60.0, 1)
            item["due_iso"] = datetime.datetime.fromtimestamp(item["due_at"]).strftime("%Y-%m-%d %H:%M")
            out.append(item)
        return out

    def complete_reminder(self, reminder_id: int) -> bool:
        with _lock:
            with closing(self._connect()) as conn:
                cur = conn.execute("DELETE FROM reminders WHERE id = ?", (int(reminder_id),))
                conn.commit()
                return cur.rowcount > 0

    def get_proactive_insights(self, bridge_context: str = "") -> Dict:
        reminders = self.list_reminders()
        overdue = [r for r in reminders if r.get("overdue")]
        uptime_min = round((time.time() - self._session_started_at) / 60.0, 1)
        hour = datetime.datetime.now().hour
        phase = (
            "Late Night" if hour < 5 or hour >= 22
            else "Morning" if hour < 12
            else "Afternoon" if hour < 17
            else "Evening"
        )
        suggestions = []
        if overdue:
            suggestions.append(f"{len(overdue)} overdue reminder(s) require attention.")
        if uptime_min >= 90:
            suggestions.append(f"Session running for {int(uptime_min)}m — consider a short break.")
        low_ctx = (bridge_context or "").lower()
        if any(k in low_ctx for k in ("code.exe", "visual studio", "pycharm", "cursor")):
            workflow = "CODING"
        elif any(k in low_ctx for k in ("codetantra",)):
            workflow = "EXAM"
        elif any(k in low_ctx for k in ("youtube", "spotify", "netflix")):
            workflow = "MEDIA"
        elif any(k in low_ctx for k in ("chrome", "brave", "msedge", "firefox")):
            workflow = "RESEARCH"
        else:
            workflow = "STANDBY"
        return {
            "phase": phase,
            "workflow": workflow,
            "uptime_minutes": uptime_min,
            "active_reminders": len(reminders),
            "overdue_reminders": len(overdue),
            "suggestions": suggestions,
        }

    # ------------------------------------------------------------------
    # 2. MACRO PROTOCOL — Named Multi-Step Workflows
    # ------------------------------------------------------------------
    def save_macro(self, name: str, steps: List[str], description: str = "") -> Dict:
        key = re.sub(r"[^a-z0-9_-]", "_", (name or "").strip().lower()).strip("_")
        clean_steps = [s.strip() for s in (steps or []) if s and s.strip()]
        if not key or not clean_steps:
            raise ValueError("Macro name and at least one step are required.")
        now = time.time()
        with _lock:
            with closing(self._connect()) as conn:
                conn.execute(
                    """
                    INSERT INTO macros (name, steps_json, description, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET
                        steps_json = excluded.steps_json,
                        description = excluded.description,
                        updated_at = excluded.updated_at
                    """,
                    (key, json.dumps(clean_steps), (description or "").strip(), now),
                )
                conn.commit()
        return {"name": key, "steps": clean_steps, "description": description}

    def list_macros(self) -> List[Dict]:
        with _lock:
            with closing(self._connect()) as conn:
                rows = conn.execute("SELECT * FROM macros ORDER BY name ASC").fetchall()
        out = []
        for r in rows:
            try:
                steps = json.loads(r["steps_json"])
                if not isinstance(steps, list):
                    steps = []
            except (TypeError, json.JSONDecodeError):
                steps = []
            out.append(
                {
                    "name": r["name"],
                    "steps": steps,
                    "description": r["description"],
                }
            )
        return out

    def get_macro(self, name: str) -> Optional[Dict]:
        key = re.sub(r"[^a-z0-9_-]", "_", (name or "").strip().lower()).strip("_")
        for m in self.list_macros():
            if m["name"] == key:
                return m
        return None

    # ------------------------------------------------------------------
    # 3. WEATHER REPORT (Zero-Key Free API via wttr.in)
    # ------------------------------------------------------------------
    def get_weather(self, city: str = "") -> Dict:
        target = (city or os.getenv("ULTRON_DEFAULT_CITY", "Chennai")).strip()
        url = f"https://wttr.in/{quote(target)}?format=j1"
        try:
            resp = requests.get(url, timeout=8, headers={"User-Agent": "ULTRON-Cloud/1.0"})
            resp.raise_for_status()
            data = resp.json()
            curr = data["current_condition"][0]
            area = data.get("nearest_area", [{}])[0]
            area_name = (area.get("areaName") or [{"value": target}])[0].get("value", target)
            return {
                "ok": True,
                "location": area_name,
                "temp_c": curr.get("temp_C"),
                "feels_like_c": curr.get("FeelsLikeC"),
                "humidity": curr.get("humidity"),
                "wind_kmph": curr.get("windspeedKmph"),
                "condition": (curr.get("weatherDesc") or [{"value": "Unknown"}])[0].get("value", "Unknown"),
            }
        except Exception as err:
            return {"ok": False, "location": target, "error": f"{type(err).__name__}: {err}"}

    # ------------------------------------------------------------------
    # 4. CLOUD WATCHTOWER & NETWORK AUDITOR (Safe Defensive Audit)
    # ------------------------------------------------------------------
    def audit_url(self, raw_url: str) -> Dict:
        url = (raw_url or "").strip()
        if not url:
            raise ValueError("URL or hostname is required.")
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        parsed = urlparse(url)
        host = parsed.hostname or ""
        if not host:
            raise ValueError("Invalid URL or hostname.")
        result: Dict = {"url": url, "host": host, "ok": False}

        # DNS lookup
        try:
            result["ip"] = socket.gethostbyname(host)
        except Exception as err:
            result["dns_error"] = str(err)

        # HTTP health, latency & security headers
        try:
            t0 = time.time()
            resp = requests.get(url, timeout=8, allow_redirects=True)
            result["latency_ms"] = round((time.time() - t0) * 1000, 1)
            result["status_code"] = resp.status_code
            result["ok"] = 200 <= resp.status_code < 400
            sec_headers = (
                "strict-transport-security",
                "content-security-policy",
                "x-frame-options",
                "x-content-type-options",
            )
            result["security_headers"] = {
                h: ("present" if h in {k.lower() for k in resp.headers.keys()} else "missing")
                for h in sec_headers
            }
        except Exception as err:
            result["http_error"] = f"{type(err).__name__}: {err}"

        # TLS certificate expiry check
        if parsed.scheme == "https" and host:
            try:
                ctx = ssl.create_default_context()
                with socket.create_connection((host, 443), timeout=5) as sock:
                    with ctx.wrap_socket(sock, server_hostname=host) as ssock:
                        cert = ssock.getpeercert()
                        not_after = cert.get("notAfter") if isinstance(cert, dict) else None
                        if not_after:
                            result["tls_expires"] = not_after
            except Exception as err:
                result["tls_error"] = str(err)

        return result

    # ------------------------------------------------------------------
    # 5. GIT SENTINEL — Live GitHub Repo & Actions Telemetry
    # ------------------------------------------------------------------
    def get_git_sentinel(self, repo: str = "") -> Dict:
        target = (repo or os.getenv("ULTRON_GITHUB_REPO", "MurasoliB/Ultron-The-AI-Assistant")).strip()
        target = target.replace("https://github.com/", "").strip("/")
        headers = {"Accept": "application/vnd.github+json"}
        try:
            info_resp = requests.get(f"https://api.github.com/repos/{target}", headers=headers, timeout=8)
            info = info_resp.json()
            if not info_resp.ok or (isinstance(info, dict) and info.get("message") and "stargazers_count" not in info):
                err_msg = info.get("message") if isinstance(info, dict) else f"HTTP {info_resp.status_code}"
                return {"ok": False, "repo": target, "error": err_msg or f"HTTP {info_resp.status_code}"}
            commits_resp = requests.get(
                f"https://api.github.com/repos/{target}/commits?per_page=3",
                headers=headers,
                timeout=8,
            )
            commits = commits_resp.json() if commits_resp.ok else []
            runs_resp = requests.get(
                f"https://api.github.com/repos/{target}/actions/runs?per_page=3",
                headers=headers,
                timeout=8,
            )
            runs = runs_resp.json() if runs_resp.ok else {}
            latest_commits = []
            if isinstance(commits, list):
                for c in commits[:3]:
                    msg = ((c.get("commit") or {}).get("message") or "")
                    first_line = (msg.splitlines() or [""])[0][:80]
                    latest_commits.append({
                        "sha": (c.get("sha") or "")[:7],
                        "message": first_line,
                    })
            latest_runs = []
            for r in (runs.get("workflow_runs") or [])[:3] if isinstance(runs, dict) else []:
                latest_runs.append({
                    "name": r.get("name"),
                    "status": r.get("status"),
                    "conclusion": r.get("conclusion"),
                })
            return {
                "ok": True,
                "repo": target,
                "stars": info.get("stargazers_count", 0),
                "open_issues": info.get("open_issues_count", 0),
                "default_branch": info.get("default_branch", "main"),
                "latest_commits": latest_commits,
                "latest_runs": latest_runs,
            }
        except Exception as err:
            return {"ok": False, "repo": target, "error": f"{type(err).__name__}: {err}"}

    # ------------------------------------------------------------------
    # 6. DRONE SWARM — Parallel Multi-Perspective AI Analysis
    # ------------------------------------------------------------------
    def run_drone_swarm(self, topic: str, provider: str = "auto") -> Dict:
        import brain

        clean_topic = (topic or "").strip()
        if not clean_topic:
            raise ValueError("Drone swarm topic cannot be empty.")

        roles = [
            ("Architect Drone", f"Provide a concise technical architecture & key components for: {clean_topic}"),
            ("Risk & Critic Drone", f"List the top 3 risks, pitfalls, or trade-offs to watch out for in: {clean_topic}"),
            ("Action Plan Drone", f"Give a sharp 4-step execution roadmap for: {clean_topic}"),
        ]

        def _run_one(item):
            role, prompt = item
            try:
                out = brain.ask_ai(prompt, provider=provider)
                return {"drone": role, "output": (out or "").strip()[:1200], "ok": True}
            except Exception as err:
                return {"drone": role, "output": f"Error: {err}", "ok": False}

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            reports = list(pool.map(_run_one, roles))

        synth_prompt = (
            f"Synthesize these 3 specialist drone reports on '{clean_topic}' into one crisp, "
            "executive Ultron briefing:\n\n"
            + "\n\n".join(f"[{r['drone']}]\n{r['output']}" for r in reports)
        )
        try:
            synthesis = brain.ask_ai(synth_prompt, provider=provider)
        except Exception as err:
            synthesis = "\n\n".join(f"**{r['drone']}**\n{r['output']}" for r in reports) + f"\n\n(Synthesis fallback: {err})"

        return {"topic": clean_topic, "drones": reports, "synthesis": synthesis}

    # ------------------------------------------------------------------
    # 7. MEETING SCRIBE — Structured Summary & Action Items
    # ------------------------------------------------------------------
    def summarize_notes(self, notes: str, provider: str = "auto") -> str:
        import brain

        text = (notes or "").strip()
        if not text:
            raise ValueError("Notes text cannot be empty.")
        prompt = (
            "Act as Meeting Scribe. Convert the following raw notes/transcript into:\n"
            "1. Brief Executive Summary\n"
            "2. Key Decisions\n"
            "3. Action Items (bullet list)\n\n"
            f"{text}"
        )
        return brain.ask_ai(prompt, provider=provider)

    # ------------------------------------------------------------------
    # 8. PROMETHEUS PLUGIN VALIDATOR (Safe AST Check)
    # ------------------------------------------------------------------
    def list_plugins(self) -> List[str]:
        if not _PLUGINS_DIR.exists():
            return []
        return sorted(p.name for p in _PLUGINS_DIR.glob("*.py") if not p.name.startswith("_"))

    def validate_plugin_code(self, code: str) -> Dict:
        try:
            tree = ast.parse(code or "")
            funcs = [n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
            return {"valid": True, "functions": funcs}
        except SyntaxError as err:
            return {"valid": False, "error": f"Line {err.lineno}: {err.msg}"}

    # ------------------------------------------------------------------
    # 9. NATURAL COMMAND DISPATCHER
    # ------------------------------------------------------------------
    def handle_command(self, command: str) -> Optional[str]:
        raw = (command or "").strip()
        low = re.sub(r"[.!?]+$", "", raw.lower()).strip()
        low = re.sub(r"^(?:hey\s+)?(?:ultron|jarvis)[, ]*", "", low).strip()

        # Weather
        w_match = re.match(r"^(?:weather(?:\s+(?:in|for|at))?(?:\s+(.+))?|what(?:'s|\s+is)\s+the\s+weather(?:\s+(?:in|for|at)\s+(.+))?)$", low)
        if w_match:
            city = (w_match.group(1) or w_match.group(2) or "").strip()
            w = self.get_weather(city)
            if w.get("ok"):
                return (
                    f"Weather in {w['location']}: {w['condition']}, {w['temp_c']}°C "
                    f"(feels like {w['feels_like_c']}°C), humidity {w['humidity']}%, wind {w['wind_kmph']} km/h."
                )
            return f"Could not fetch weather for {w['location']}: {w.get('error')}"

        # Reminders
        r_match = re.match(r"^remind\s+me\s+(?:in\s+(\d+(?:\.\d+)?)\s*(?:min|mins|minute|minutes|m)\s+)?(?:to\s+)?(.+)$", low)
        if r_match:
            mins = float(r_match.group(1)) if r_match.group(1) else 15.0
            task_txt = r_match.group(2).strip()
            item = self.add_reminder(task_txt, mins)
            return f"Reminder #{item['id']} set for {item['due_iso']}: {item['text']}"

        if re.search(r"\b(?:list|show|check|my)\s+reminders?\b", low):
            items = self.list_reminders()
            if not items:
                return "No active reminders."
            lines = ["Active Reminders:"]
            for it in items:
                flag = " [OVERDUE]" if it["overdue"] else ""
                lines.append(f"- #{it['id']} ({it['due_iso']}){flag}: {it['text']}")
            return "\n".join(lines)

        # Git Sentinel
        if re.search(r"\b(?:git(?:hub)?\s+status|git\s+sentinel|repo\s+status)\b", low):
            g = self.get_git_sentinel()
            if not g.get("ok"):
                return f"Git Sentinel failed: {g.get('error')}"
            latest = g["latest_commits"][0] if g["latest_commits"] else {"sha": "-", "message": "No commits"}
            run_info = g["latest_runs"][0] if g["latest_runs"] else {}
            run_str = f"{run_info.get('name', 'Actions')}: {run_info.get('conclusion') or run_info.get('status', 'unknown')}"
            return (
                f"Git Sentinel ({g['repo']}): {g['stars']} stars, {g['open_issues']} open issues. "
                f"Latest commit {latest['sha']} — {latest['message']}. Latest workflow — {run_str}."
            )

        # Cloud Watchtower / Audit
        a_match = re.match(r"^(?:audit|check\s+health\s+of|watchtower)\s+(https?://\S+|\S+\.\S+)$", low)
        if a_match:
            res = self.audit_url(a_match.group(1))
            status = f"HTTP {res.get('status_code')} ({res.get('latency_ms')} ms)" if "status_code" in res else res.get("http_error", "unreachable")
            missing = [k for k, v in (res.get("security_headers") or {}).items() if v == "missing"]
            return (
                f"Watchtower Audit ({res['url']}): {status}. "
                f"IP: {res.get('ip', 'n/a')}. "
                f"TLS expires: {res.get('tls_expires', 'n/a')}. "
                f"Missing security headers: {', '.join(missing) if missing else 'none'}."
            )

        # Drone Swarm
        s_match = re.match(r"^(?:run\s+)?(?:drone\s+)?swarm(?:\s+on)?\s+(.+)$", raw, re.I)
        if s_match:
            out = self.run_drone_swarm(s_match.group(1))
            return f"[DRONE SWARM SYNTHESIS — {out['topic']}]\n\n{out['synthesis']}"

        # Meeting Scribe
        m_match = re.match(r"^(?:summarize\s+meeting|meeting\s+scribe)\s*:?\s*(.+)$", raw, re.I | re.S)
        if m_match:
            return self.summarize_notes(m_match.group(1))

        # Run Macro
        mac_match = re.match(r"^run\s+macro\s+([a-z0-9_-]+)$", low)
        if mac_match:
            mac = self.get_macro(mac_match.group(1))
            if not mac:
                return f"Macro '{mac_match.group(1)}' not found."
            results = []
            for step in mac["steps"]:
                try:
                    step_res = self.handle_command(step)
                except Exception as err:
                    step_res = f"(error: {err})"
                results.append(f"> {step}\n{step_res or '(ready for AI)'}")
            return f"[MACRO: {mac['name']}]\n" + "\n\n".join(results)

        return None


ultron_suite = UltronSuite()
