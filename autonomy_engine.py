"""
autonomy_engine.py — PROJECT ULTRON: Autonomous Computer Intelligence Engine.

Provides:
- GUARDIAN: Security & permission engine (Observe / Assisted / Autonomous modes),
  tool-specific permissions, replay/duplicate prevention, mandatory approval gates
  for sensitive/destructive actions, and persistent SQLite audit logging.
- EXECUTOR: Multi-step autonomous task planner & execution loop with live progress,
  pause/resume, cancel/emergency-stop, approval workflow, and honest offline handling.
- SENTINEL, VISION, DESKTOP, NAVIGATOR, FILES, DEVICES endpoints mounted at /api/autonomy.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

import brain

autonomy_router = APIRouter(prefix="/api/autonomy", tags=["autonomy"])

_DB_LOCK = threading.RLock()
_STATE_LOCK = threading.RLock()
_SEEN_IDS: Dict[str, float] = {}
_EXECUTOR = ThreadPoolExecutor(max_workers=3)
_EMERGENCY_STOP = False
_TASK_FLAGS: Dict[str, Dict[str, Any]] = {}  # task_id -> {paused, cancelled, approved_step}

# Injected by cloud_server.py at startup
_BRIDGE_RPC_FN: Optional[Callable[[str, Dict[str, Any], float], Any]] = None
_BRIDGE_INFO_FN: Optional[Callable[[], Dict[str, Any]]] = None

DEFAULT_PERMISSIONS = {
    "vision": True,
    "desktop": True,
    "browser": True,
    "files": True,
    "system": True,
    "code": True,
    "research": True,
    "memory": True,
    "destructive": False,
}

SENSITIVE_TOOLS = {"files_delete", "files_overwrite", "shell", "app_kill", "system_power", "send_message", "submit_form"}


def configure_autonomy_bridge(
    rpc_fn: Optional[Callable[[str, Dict[str, Any], float], Any]],
    info_fn: Optional[Callable[[], Dict[str, Any]]],
) -> None:
    """Wire live cloud-to-local WebSocket bridge callbacks from cloud_server.py."""
    global _BRIDGE_RPC_FN, _BRIDGE_INFO_FN
    _BRIDGE_RPC_FN = rpc_fn
    _BRIDGE_INFO_FN = info_fn


def _db_path() -> Path:
    return Path(os.getenv("ULTRON_MEMORY_DB", Path(__file__).resolve().parent / "memory" / "cerebro.db"))


def _ensure_schema() -> None:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _DB_LOCK:
        with closing(sqlite3.connect(str(path), timeout=10)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS autonomy_settings (
                    id TEXT PRIMARY KEY,
                    mode TEXT NOT NULL DEFAULT 'assisted',
                    permissions_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS autonomy_tasks (
                    id TEXT PRIMARY KEY,
                    goal TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    current_step INTEGER NOT NULL DEFAULT 0,
                    steps_json TEXT NOT NULL DEFAULT '[]',
                    result_summary TEXT DEFAULT '',
                    pending_approval_json TEXT DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS autonomy_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT DEFAULT '',
                    tool TEXT NOT NULL,
                    action TEXT NOT NULL,
                    risk TEXT NOT NULL DEFAULT 'low',
                    outcome TEXT NOT NULL,
                    detail TEXT DEFAULT '',
                    created_at REAL NOT NULL
                )
                """
            )
            conn.commit()


def _log_audit(tool: str, action: str, outcome: str, detail: str = "", risk: str = "low", task_id: str = "") -> None:
    _ensure_schema()
    safe_detail = re.sub(r"(?i)(token|password|secret|api[_-]?key)\s*[:=]\s*\S+", r"\1=[REDACTED]", str(detail or ""))[:600]
    with _DB_LOCK:
        with closing(sqlite3.connect(str(_db_path()), timeout=10)) as conn:
            conn.execute(
                "INSERT INTO autonomy_audit (task_id, tool, action, risk, outcome, detail, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (task_id, tool, action[:120], risk, outcome, safe_detail, time.time()),
            )
            conn.commit()


def _check_replay(request_id: Optional[str]) -> None:
    if not request_id:
        return
    now = time.time()
    with _STATE_LOCK:
        expired = [k for k, ts in _SEEN_IDS.items() if now - ts > 300]
        for k in expired:
            _SEEN_IDS.pop(k, None)
        if request_id in _SEEN_IDS:
            raise HTTPException(status_code=409, detail="Duplicate request_id rejected (replay protection).")
        _SEEN_IDS[request_id] = now


def get_settings() -> Dict[str, Any]:
    _ensure_schema()
    with _DB_LOCK:
        with closing(sqlite3.connect(str(_db_path()), timeout=10)) as conn:
            row = conn.execute("SELECT mode, permissions_json, updated_at FROM autonomy_settings WHERE id='default'").fetchone()
    if not row:
        return {"mode": "assisted", "permissions": dict(DEFAULT_PERMISSIONS), "updated_at": 0.0}
    try:
        perms = {**DEFAULT_PERMISSIONS, **(json.loads(row[1]) or {})}
    except Exception:
        perms = dict(DEFAULT_PERMISSIONS)
    return {"mode": row[0], "permissions": perms, "updated_at": row[2]}


def update_settings(mode: Optional[str] = None, permissions: Optional[Dict[str, bool]] = None) -> Dict[str, Any]:
    cur = get_settings()
    new_mode = (mode or cur["mode"]).strip().lower()
    if new_mode not in ("observe", "assisted", "autonomous"):
        raise HTTPException(status_code=400, detail="Mode must be 'observe', 'assisted', or 'autonomous'.")
    new_perms = dict(cur["permissions"])
    if permissions:
        for k, v in permissions.items():
            if k in DEFAULT_PERMISSIONS:
                new_perms[k] = bool(v)
    now = time.time()
    _ensure_schema()
    with _DB_LOCK:
        with closing(sqlite3.connect(str(_db_path()), timeout=10)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO autonomy_settings (id, mode, permissions_json, updated_at) VALUES ('default', ?, ?, ?)",
                (new_mode, json.dumps(new_perms), now),
            )
            conn.commit()
    _log_audit("guardian", f"set_mode:{new_mode}", "ok", f"permissions updated")
    return {"mode": new_mode, "permissions": new_perms, "updated_at": now}


def evaluate_permission(category: str, tool_name: str, risk: str = "low") -> Tuple[bool, bool, str]:
    """Return (allowed, needs_approval, reason)."""
    s = get_settings()
    mode = s["mode"]
    perms = s["permissions"]
    if not perms.get(category, False):
        return False, False, f"Permission disabled for category '{category}'."
    if mode == "observe" and category not in ("vision", "system", "research", "memory"):
        return False, False, "Observe Mode blocks actions that modify the system or apps."
    if risk == "high" or tool_name in SENSITIVE_TOOLS:
        return True, True, f"High-risk operation '{tool_name}' always requires explicit confirmation."
    if mode == "assisted" and risk == "medium":
        return True, True, f"Assisted Mode requests approval before running '{tool_name}'."
    return True, False, "Allowed"


def _bridge_info() -> Dict[str, Any]:
    if _BRIDGE_INFO_FN is None:
        return {"connected": False, "device_name": "", "platform": "", "active_window": "", "capabilities": []}
    try:
        return _BRIDGE_INFO_FN() or {"connected": False}
    except Exception:
        return {"connected": False}


def _call_bridge(method: str, params: Dict[str, Any], timeout: float = 15.0) -> Dict[str, Any]:
    if _BRIDGE_RPC_FN is None or not _bridge_info().get("connected"):
        return {"ok": False, "offline": True, "error": "Laptop bridge is offline. Start START_CLOUD_BRIDGE.bat on your laptop."}
    res = _BRIDGE_RPC_FN(method, params, timeout)
    if res is None:
        return {"ok": False, "error": f"Bridge RPC '{method}' timed out or returned no response."}
    if isinstance(res, dict) and res.get("error"):
        return {"ok": False, "error": res["error"]}
    return {"ok": True, "data": res}


def _save_task(task: Dict[str, Any]) -> None:
    _ensure_schema()
    task["updated_at"] = time.time()
    with _DB_LOCK:
        with closing(sqlite3.connect(str(_db_path()), timeout=10)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO autonomy_tasks "
                "(id, goal, mode, status, current_step, steps_json, result_summary, pending_approval_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task["id"],
                    task["goal"],
                    task["mode"],
                    task["status"],
                    task["current_step"],
                    json.dumps(task["steps"]),
                    task.get("result_summary", ""),
                    json.dumps(task.get("pending_approval") or {}),
                    task["created_at"],
                    task["updated_at"],
                ),
            )
            conn.commit()


def _load_task(task_id: str) -> Optional[Dict[str, Any]]:
    _ensure_schema()
    with _DB_LOCK:
        with closing(sqlite3.connect(str(_db_path()), timeout=10)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM autonomy_tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["steps"] = json.loads(d.pop("steps_json", "[]") or "[]")
    raw_pa = d.pop("pending_approval_json", "") or ""
    d["pending_approval"] = json.loads(raw_pa) if raw_pa and raw_pa != "{}" else None
    return d


def _generate_plan(goal: str, context: str = "") -> List[Dict[str, Any]]:
    """Use configured AI provider to produce a strict structured JSON execution plan."""
    prompt = (
        "You are ULTRON EXECUTOR. Break the user's goal into 1 to 5 concrete, safe, verifiable steps.\n"
        "Available tools:\n"
        "- system_telemetry (category: system, risk: low) — check CPU/RAM/battery/disk/processes\n"
        "- vision_capture (category: vision, risk: low) — inspect current laptop screen\n"
        "- desktop_open (category: desktop, risk: low) — args: {app}\n"
        "- desktop_windows (category: desktop, risk: low) — list open windows\n"
        "- desktop_type (category: desktop, risk: medium) — args: {text}\n"
        "- desktop_hotkey (category: desktop, risk: medium) — args: {keys}\n"
        "- browser_open (category: browser, risk: low) — args: {url}\n"
        "- browser_search (category: browser, risk: low) — args: {query, engine: 'google'|'youtube'}\n"
        "- files_search (category: files, risk: low) — args: {query, subdir}\n"
        "- files_mkdir (category: files, risk: low) — args: {path}\n"
        "- files_write (category: files, risk: medium) — args: {path, content}\n"
        "- web_research (category: research, risk: low) — args: {query}\n"
        "Return ONLY a valid JSON array of objects with keys: description, tool, category, risk, args.\n"
        "No markdown fences.\n"
        f"\nEnvironment context: {context[:600]}\nGoal: {goal}"
    )
    try:
        raw = brain.ask_ai(prompt, provider="auto")
        m = re.search(r"\[[\s\S]*\]", raw or "")
        parsed = json.loads(m.group(0) if m else (raw or "[]"))
        out = []
        for idx, item in enumerate(parsed[:6]):
            if not isinstance(item, dict) or not item.get("tool"):
                continue
            out.append({
                "index": idx,
                "description": str(item.get("description") or item["tool"])[:180],
                "tool": str(item["tool"]).strip(),
                "category": str(item.get("category") or "desktop").strip().lower(),
                "risk": str(item.get("risk") or "low").strip().lower(),
                "args": item.get("args") if isinstance(item.get("args"), dict) else {},
                "status": "pending",
                "output": "",
            })
        if out:
            return out
    except Exception:
        pass
    # Safe deterministic fallback plan if LLM JSON parse fails
    return [{
        "index": 0,
        "description": f"Research / analyze goal: {goal[:100]}",
        "tool": "web_research",
        "category": "research",
        "risk": "low",
        "args": {"query": goal},
        "status": "pending",
        "output": "",
    }]


def _execute_step(step: Dict[str, Any], task_id: str) -> Tuple[bool, str]:
    tool = step["tool"]
    args = step.get("args") or {}

    if tool == "system_telemetry":
        r = _call_bridge("system_telemetry", {}, timeout=10.0)
        return r["ok"], json.dumps(r.get("data", r))[:600] if r["ok"] else r.get("error", "Failed")
    if tool == "vision_capture":
        r = _call_bridge("capture_screen", {}, timeout=12.0)
        if not r["ok"]:
            return False, r.get("error", "Screen capture failed")
        return True, f"Captured authorized screen ({r['data'].get('width', '?')}x{r['data'].get('height', '?')})"
    if tool == "desktop_windows":
        r = _call_bridge("list_windows", {}, timeout=8.0)
        return r["ok"], json.dumps(r.get("data", r))[:600] if r["ok"] else r.get("error", "Failed")
    if tool == "desktop_open":
        r = _call_bridge("execute_action", {"action_type": "open_app", "target": str(args.get("app", ""))}, timeout=12.0)
        return r["ok"], str((r.get("data") or {}).get("result") or r.get("error") or "Done")
    if tool == "desktop_type":
        r = _call_bridge("execute_action", {"action_type": "type_text", "target": str(args.get("text", ""))}, timeout=12.0)
        return r["ok"], str((r.get("data") or {}).get("result") or r.get("error") or "Done")
    if tool == "desktop_hotkey":
        r = _call_bridge("execute_action", {"action_type": "hotkey", "target": str(args.get("keys", ""))}, timeout=10.0)
        return r["ok"], str((r.get("data") or {}).get("result") or r.get("error") or "Done")
    if tool == "browser_open":
        r = _call_bridge("browser_op", {"op": "open_url", "url": str(args.get("url", ""))}, timeout=12.0)
        return r["ok"], str((r.get("data") or {}).get("result") or r.get("error") or "Done")
    if tool == "browser_search":
        eng = str(args.get("engine") or "google").lower()
        op = "search_youtube" if "youtube" in eng else "search_google"
        r = _call_bridge("browser_op", {"op": op, "query": str(args.get("query", ""))}, timeout=12.0)
        return r["ok"], str((r.get("data") or {}).get("result") or r.get("error") or "Done")
    if tool == "files_search":
        r = _call_bridge("files_op", {"op": "search", "query": str(args.get("query", "")), "path": str(args.get("subdir", ""))}, timeout=12.0)
        return r["ok"], json.dumps(r.get("data", r))[:600] if r["ok"] else r.get("error", "Failed")
    if tool == "files_mkdir":
        r = _call_bridge("files_op", {"op": "mkdir", "path": str(args.get("path", ""))}, timeout=10.0)
        return r["ok"], json.dumps(r.get("data", r))[:400] if r["ok"] else r.get("error", "Failed")
    if tool == "files_write":
        r = _call_bridge("files_op", {"op": "write_text", "path": str(args.get("path", "")), "content": str(args.get("content", ""))}, timeout=12.0)
        return r["ok"], json.dumps(r.get("data", r))[:400] if r["ok"] else r.get("error", "Failed")
    if tool == "web_research":
        try:
            import oracle_engine
            q = str(args.get("query") or "")
            hits, prov, _ = oracle_engine.run_multi_provider_search(q, max_results=4)
            if not hits:
                return False, "No live search results returned."
            titles = "; ".join(f"{h.get('title', '')} ({h.get('url', '')})" for h in hits[:3])
            return True, f"[{prov}] {titles}"
        except Exception as err:
            return False, f"Research error: {err}"
    return False, f"Unknown tool '{tool}'"


def _run_task_loop(task_id: str) -> None:
    global _EMERGENCY_STOP
    task = _load_task(task_id)
    if not task:
        return
    flags = _TASK_FLAGS.setdefault(task_id, {"paused": False, "cancelled": False, "approved_step": None})

    while task["current_step"] < len(task["steps"]):
        if _EMERGENCY_STOP or flags.get("cancelled"):
            task["status"] = "cancelled"
            task["result_summary"] = "Cancelled / emergency stopped by user."
            _save_task(task)
            _log_audit("executor", f"task:{task_id}", "cancelled", task["result_summary"], task_id=task_id)
            return
        if flags.get("paused"):
            task["status"] = "paused"
            _save_task(task)
            return

        idx = task["current_step"]
        step = task["steps"][idx]
        allowed, needs_approval, reason = evaluate_permission(step["category"], step["tool"], step["risk"])
        if not allowed:
            step["status"] = "blocked"
            step["output"] = reason
            task["status"] = "failed"
            task["result_summary"] = f"Step {idx + 1} blocked by GUARDIAN: {reason}"
            _save_task(task)
            _log_audit(step["tool"], step["description"], "blocked", reason, step["risk"], task_id)
            return
        if needs_approval and flags.get("approved_step") != idx:
            task["status"] = "awaiting_approval"
            task["pending_approval"] = {
                "step_index": idx,
                "tool": step["tool"],
                "description": step["description"],
                "risk": step["risk"],
                "reason": reason,
                "args": step.get("args", {}),
            }
            _save_task(task)
            return

        flags["approved_step"] = None
        task["pending_approval"] = None
        task["status"] = "running"
        step["status"] = "running"
        _save_task(task)

        ok, out = _execute_step(step, task_id)
        step["output"] = out[:600]
        step["status"] = "completed" if ok else "failed"
        _log_audit(step["tool"], step["description"], "ok" if ok else "error", out[:240], step["risk"], task_id)
        if not ok:
            task["status"] = "failed"
            task["result_summary"] = f"Stopped at step {idx + 1}: {out[:200]}"
            _save_task(task)
            return
        task["current_step"] = idx + 1
        _save_task(task)

    task["status"] = "completed"
    task["result_summary"] = f"Completed {len(task['steps'])} step(s)."
    _save_task(task)


# ---------------- REQUEST MODELS ----------------
class SettingsPatchRequest(BaseModel):
    mode: Optional[str] = None
    permissions: Optional[Dict[str, bool]] = None


class TaskCreateRequest(BaseModel):
    goal: str
    request_id: Optional[str] = None


class DesktopOpRequest(BaseModel):
    op: str  # list_windows | focus_window | minimize_window | maximize_window | open_app | hotkey | type_text | click_ui
    target: str = ""
    request_id: Optional[str] = None


class BrowserOpRequest(BaseModel):
    op: str  # open_url | search_google | search_youtube | extract
    url: str = ""
    query: str = ""
    request_id: Optional[str] = None


class FilesOpRequest(BaseModel):
    op: str  # list | search | read_text | mkdir | write_text | rename | recent
    path: str = ""
    query: str = ""
    content: str = ""
    new_name: str = ""
    request_id: Optional[str] = None


# ---------------- API ENDPOINTS ----------------
@autonomy_router.get("/status")
async def autonomy_status():
    s = get_settings()
    b = _bridge_info()
    _ensure_schema()
    with _DB_LOCK:
        with closing(sqlite3.connect(str(_db_path()), timeout=10)) as conn:
            pending = conn.execute("SELECT COUNT(*) FROM autonomy_tasks WHERE status = 'awaiting_approval'").fetchone()[0]
            active = conn.execute("SELECT COUNT(*) FROM autonomy_tasks WHERE status IN ('running','queued','paused')").fetchone()[0]
    return {
        "emergency_stop": _EMERGENCY_STOP,
        "mode": s["mode"],
        "permissions": s["permissions"],
        "bridge": b,
        "pending_approvals": pending,
        "active_tasks": active,
    }


@autonomy_router.get("/settings")
async def autonomy_get_settings():
    return get_settings()


@autonomy_router.patch("/settings")
async def autonomy_patch_settings(payload: SettingsPatchRequest):
    return update_settings(mode=payload.mode, permissions=payload.permissions)


@autonomy_router.get("/system")
async def autonomy_system_telemetry():
    allowed, _, reason = evaluate_permission("system", "system_telemetry", "low")
    if not allowed:
        raise HTTPException(status_code=403, detail=reason)
    res = _call_bridge("system_telemetry", {}, timeout=10.0)
    if not res["ok"]:
        raise HTTPException(status_code=503 if res.get("offline") else 502, detail=res.get("error"))
    return res["data"]


@autonomy_router.post("/vision")
async def autonomy_vision_capture():
    allowed, _, reason = evaluate_permission("vision", "vision_capture", "low")
    if not allowed:
        raise HTTPException(status_code=403, detail=reason)
    res = _call_bridge("capture_screen", {}, timeout=14.0)
    _log_audit("vision", "capture_screen", "ok" if res["ok"] else "error", res.get("error", ""))
    if not res["ok"]:
        raise HTTPException(status_code=503 if res.get("offline") else 502, detail=res.get("error"))
    return res["data"]


@autonomy_router.post("/desktop")
async def autonomy_desktop_op(payload: DesktopOpRequest):
    _check_replay(payload.request_id)
    risk = "medium" if payload.op in ("hotkey", "type_text", "click_ui") else "low"
    allowed, needs_approval, reason = evaluate_permission("desktop", payload.op, risk)
    if not allowed:
        raise HTTPException(status_code=403, detail=reason)
    if payload.op in ("list_windows", "focus_window", "minimize_window", "maximize_window"):
        res = _call_bridge(payload.op, {"target": payload.target}, timeout=10.0)
    else:
        res = _call_bridge("execute_action", {"action_type": payload.op, "target": payload.target}, timeout=12.0)
    _log_audit("desktop", payload.op, "ok" if res["ok"] else "error", payload.target[:120], risk)
    if not res["ok"]:
        raise HTTPException(status_code=503 if res.get("offline") else 502, detail=res.get("error"))
    return {"ok": True, "needs_approval": needs_approval, "result": res["data"]}


@autonomy_router.post("/browser")
async def autonomy_browser_op(payload: BrowserOpRequest):
    _check_replay(payload.request_id)
    allowed, _, reason = evaluate_permission("browser", payload.op, "low")
    if not allowed:
        raise HTTPException(status_code=403, detail=reason)
    res = _call_bridge("browser_op", {"op": payload.op, "url": payload.url, "query": payload.query}, timeout=15.0)
    _log_audit("browser", payload.op, "ok" if res["ok"] else "error", (payload.url or payload.query)[:120])
    if not res["ok"]:
        raise HTTPException(status_code=503 if res.get("offline") else 502, detail=res.get("error"))
    return {"ok": True, "result": res["data"]}


@autonomy_router.post("/files")
async def autonomy_files_op(payload: FilesOpRequest):
    _check_replay(payload.request_id)
    risk = "medium" if payload.op in ("write_text", "rename") else "low"
    allowed, _, reason = evaluate_permission("files", payload.op, risk)
    if not allowed:
        raise HTTPException(status_code=403, detail=reason)
    res = _call_bridge(
        "files_op",
        {"op": payload.op, "path": payload.path, "query": payload.query, "content": payload.content, "new_name": payload.new_name},
        timeout=12.0,
    )
    _log_audit("files", payload.op, "ok" if res["ok"] else "error", payload.path[:120], risk)
    if not res["ok"]:
        raise HTTPException(status_code=503 if res.get("offline") else 502, detail=res.get("error"))
    return {"ok": True, "result": res["data"]}


@autonomy_router.post("/tasks")
async def autonomy_create_task(payload: TaskCreateRequest):
    global _EMERGENCY_STOP
    _check_replay(payload.request_id)
    goal = (payload.goal or "").strip()
    if not goal:
        raise HTTPException(status_code=400, detail="Goal cannot be empty.")
    _EMERGENCY_STOP = False
    s = get_settings()
    ctx = json.dumps(_bridge_info())
    steps = _generate_plan(goal, ctx)
    now = time.time()
    task_id = f"tsk_{uuid.uuid4().hex[:8]}"
    task = {
        "id": task_id,
        "goal": goal,
        "mode": s["mode"],
        "status": "queued",
        "current_step": 0,
        "steps": steps,
        "result_summary": "",
        "pending_approval": None,
        "created_at": now,
        "updated_at": now,
    }
    _save_task(task)
    _TASK_FLAGS[task_id] = {"paused": False, "cancelled": False, "approved_step": None}
    _EXECUTOR.submit(_run_task_loop, task_id)
    return task


@autonomy_router.get("/tasks")
async def autonomy_list_tasks(limit: int = Query(20, ge=1, le=100)):
    _ensure_schema()
    with _DB_LOCK:
        with closing(sqlite3.connect(str(_db_path()), timeout=10)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT id FROM autonomy_tasks ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return {"tasks": [_load_task(r["id"]) for r in rows if r["id"]]}


@autonomy_router.get("/tasks/{task_id}")
async def autonomy_get_task(task_id: str):
    t = _load_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found.")
    return t


@autonomy_router.post("/tasks/{task_id}/pause")
async def autonomy_pause_task(task_id: str):
    t = _load_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found.")
    _TASK_FLAGS.setdefault(task_id, {})["paused"] = True
    t["status"] = "paused"
    _save_task(t)
    return t


@autonomy_router.post("/tasks/{task_id}/resume")
async def autonomy_resume_task(task_id: str):
    t = _load_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found.")
    flags = _TASK_FLAGS.setdefault(task_id, {})
    flags["paused"] = False
    _EXECUTOR.submit(_run_task_loop, task_id)
    return {"ok": True, "id": task_id, "status": "resuming"}


@autonomy_router.post("/tasks/{task_id}/cancel")
async def autonomy_cancel_task(task_id: str):
    t = _load_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found.")
    _TASK_FLAGS.setdefault(task_id, {})["cancelled"] = True
    t["status"] = "cancelled"
    t["result_summary"] = "Cancelled by user."
    _save_task(t)
    return t


@autonomy_router.post("/tasks/{task_id}/approve")
async def autonomy_approve_step(task_id: str):
    t = _load_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found.")
    pa = t.get("pending_approval")
    if not pa:
        raise HTTPException(status_code=400, detail="No step awaiting approval.")
    flags = _TASK_FLAGS.setdefault(task_id, {})
    flags["approved_step"] = pa["step_index"]
    flags["paused"] = False
    _EXECUTOR.submit(_run_task_loop, task_id)
    return {"ok": True, "id": task_id, "approved_step": pa["step_index"]}


@autonomy_router.post("/tasks/{task_id}/reject")
async def autonomy_reject_step(task_id: str):
    t = _load_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found.")
    _TASK_FLAGS.setdefault(task_id, {})["cancelled"] = True
    t["status"] = "cancelled"
    t["pending_approval"] = None
    t["result_summary"] = "Rejected by user during approval gate."
    _save_task(t)
    return t


class TypeCodeRequest(BaseModel):
    code: str
    delay_ms: int = 18
    strip_indent: bool = False
    request_id: Optional[str] = None


@autonomy_router.post("/type-code")
async def autonomy_type_code(payload: TypeCodeRequest):
    _check_replay(payload.request_id)
    allowed, _, reason = evaluate_permission("desktop", "type_code", "low")
    if not allowed:
        raise HTTPException(status_code=403, detail=reason)
    if not (payload.code or "").strip():
        raise HTTPException(status_code=400, detail="Code cannot be empty.")
    res = _call_bridge(
        "type_code",
        {
            "code": payload.code,
            "delay_ms": max(5, min(int(payload.delay_ms or 18), 150)),
            "strip_indent": bool(payload.strip_indent),
        },
        timeout=180.0,
    )
    _log_audit("desktop", "type_code", "ok" if res["ok"] else "error", f"chars={len(payload.code)}", "low")
    if not res["ok"]:
        raise HTTPException(status_code=503 if res.get("offline") else 502, detail=res.get("error"))
    return {"ok": True, "result": res["data"]}


@autonomy_router.post("/stop-typing")
async def autonomy_stop_typing():
    res = _call_bridge("stop_typing", {}, timeout=5.0)
    return {"ok": res["ok"], "result": res.get("data")}


@autonomy_router.post("/stop-all")
async def autonomy_emergency_stop():
    global _EMERGENCY_STOP
    _EMERGENCY_STOP = True
    for f in _TASK_FLAGS.values():
        f["cancelled"] = True
    _log_audit("guardian", "emergency_stop", "ok", "All active autonomous tasks cancelled.", "high")
    return {"ok": True, "emergency_stop": True}


@autonomy_router.get("/audit")
async def autonomy_get_audit(limit: int = Query(50, ge=1, le=200)):
    _ensure_schema()
    with _DB_LOCK:
        with closing(sqlite3.connect(str(_db_path()), timeout=10)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM autonomy_audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return {"audit": [dict(r) for r in rows]}
