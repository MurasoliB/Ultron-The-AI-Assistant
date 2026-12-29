"""
ide_server.py — Backend API router for the ULTRON Cloud IDE (/api/ide/*).

Provides:
1. POST /api/ide/run-python   — Isolated Python execution via `python -I -c`
2. POST /api/ide/lint         — Python (ast.parse) and JSON (json.loads) linting
3. POST /api/ide/format       — JSON pretty-print and whitespace cleanup
4. GET  /api/ide/templates    — 4 complete starter templates
5. GET/POST/DELETE /api/ide/workspaces — Persistent SQLite workspaces in memory/cerebro.db
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

MAX_OUTPUT_CHARS = 16 * 1024  # 16KB cap per stream
RUN_TIMEOUT_SECONDS = 6

router = APIRouter(prefix="/api/ide", tags=["ide"])


class RunPythonRequest(BaseModel):
    code: str = ""


class LintRequest(BaseModel):
    path: str = ""
    content: str = ""


class FormatRequest(BaseModel):
    path: str = ""
    content: str = ""


class WorkspaceFile(BaseModel):
    path: str
    content: str = ""


class WorkspaceSaveRequest(BaseModel):
    name: str
    files: List[WorkspaceFile] = Field(default_factory=list)


def _get_db_path() -> Path:
    return Path(os.getenv("ULTRON_MEMORY_DB", Path(__file__).resolve().parent / "memory" / "cerebro.db"))


def _ensure_workspaces_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ide_workspaces (
            name TEXT PRIMARY KEY,
            files_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def _cap_output(text: Optional[str | bytes], limit: int = MAX_OUTPUT_CHARS) -> str:
    if text is None:
        return ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    if len(text) <= limit:
        return text
    suffix = "\n... [truncated]"
    return text[: max(0, limit - len(suffix))] + suffix


def _execute_python_sync(code: str) -> Dict[str, Any]:
    started = time.perf_counter()
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", code],
            timeout=RUN_TIMEOUT_SECONDS,
            capture_output=True,
            text=True,
        )
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        return {
            "stdout": _cap_output(proc.stdout),
            "stderr": _cap_output(proc.stderr),
            "exit_code": proc.returncode,
            "duration_ms": duration_ms,
        }
    except subprocess.TimeoutExpired as exc:
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        err_out = _cap_output(exc.stderr)
        timeout_msg = f"Execution timed out after {RUN_TIMEOUT_SECONDS}s."
        combined_err = f"{err_out}\n{timeout_msg}".strip() if err_out else timeout_msg
        return {
            "stdout": _cap_output(exc.stdout),
            "stderr": _cap_output(combined_err),
            "exit_code": -1,
            "duration_ms": duration_ms,
        }
    except Exception as exc:
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        return {
            "stdout": "",
            "stderr": _cap_output(f"Execution failed: {exc}"),
            "exit_code": -1,
            "duration_ms": duration_ms,
        }


@router.post("/run-python")
async def run_python_endpoint(payload: RunPythonRequest) -> Dict[str, Any]:
    return await run_in_threadpool(_execute_python_sync, payload.code)


@router.post("/lint")
async def lint_endpoint(payload: LintRequest) -> Dict[str, Any]:
    path = (payload.path or "").strip().lower()
    content = payload.content or ""
    problems: List[Dict[str, Any]] = []

    if path.endswith(".py"):
        try:
            ast.parse(content, filename=payload.path or "<string>")
        except SyntaxError as err:
            problems.append(
                {
                    "severity": "error",
                    "line": err.lineno or 1,
                    "col": err.offset or 1,
                    "message": err.msg or str(err),
                }
            )
        except ValueError as err:
            problems.append(
                {
                    "severity": "error",
                    "line": 1,
                    "col": 1,
                    "message": str(err),
                }
            )
    elif path.endswith(".json"):
        try:
            json.loads(content)
        except json.JSONDecodeError as err:
            problems.append(
                {
                    "severity": "error",
                    "line": err.lineno or 1,
                    "col": err.colno or 1,
                    "message": err.msg,
                }
            )

    return {"problems": problems}


@router.post("/format")
async def format_endpoint(payload: FormatRequest) -> Dict[str, Any]:
    path = (payload.path or "").strip().lower()
    content = payload.content or ""

    if path.endswith(".json"):
        try:
            parsed = json.loads(content)
            formatted = json.dumps(parsed, indent=2, ensure_ascii=False) + "\n"
            return {"ok": True, "formatted": formatted, "error": None}
        except json.JSONDecodeError as err:
            return {
                "ok": False,
                "formatted": content,
                "error": f"JSON parse error at line {err.lineno}, col {err.colno}: {err.msg}",
            }

    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in normalized.split("\n")]
    formatted = "\n".join(lines).rstrip("\n")
    if formatted:
        formatted += "\n"
    return {"ok": True, "formatted": formatted, "error": None}


_TEMPLATES: List[Dict[str, Any]] = [
    {
        "id": "ecommerce",
        "name": "NovaCart Storefront",
        "description": "Modern dark-mode e-commerce storefront with category filter and live shopping cart.",
        "files": [
            {
                "path": "index.html",
                "content": """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>NovaCart — Tech Storefront</title>
  <link rel="stylesheet" href="styles.css" />
</head>
<body>
  <header class="topbar">
    <div class="brand">Nova<span>Cart</span></div>
    <div class="filters">
      <button class="filter active" data-cat="all">All</button>
      <button class="filter" data-cat="audio">Audio</button>
      <button class="filter" data-cat="wearables">Wearables</button>
    </div>
    <button id="cart-btn" class="cart-btn">Cart (<span id="cart-count">0</span>) · $<span id="cart-total">0</span></button>
  </header>
  <main id="product-grid" class="grid"></main>
  <script src="app.js"></script>
</body>
</html>
""",
            },
            {
                "path": "styles.css",
                "content": """* { box-sizing: border-box; margin: 0; padding: 0; font-family: system-ui, -apple-system, sans-serif; }
body { background: #0b1020; color: #e2e8f0; min-height: 100vh; }
.topbar { display: flex; align-items: center; justify-content: space-between; padding: 16px 28px; border-bottom: 1px solid #1e293b; background: #0f172a; }
.brand { font-size: 20px; font-weight: 700; letter-spacing: 0.5px; }
.brand span { color: #38bdf8; }
.filters { display: flex; gap: 8px; }
.filter, .cart-btn { background: #1e293b; color: #e2e8f0; border: 1px solid #334155; padding: 8px 14px; border-radius: 8px; cursor: pointer; }
.filter.active { background: #0284c7; border-color: #38bdf8; }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 18px; padding: 28px; }
.card { background: #111827; border: 1px solid #1f2937; border-radius: 12px; padding: 18px; display: flex; flex-direction: column; gap: 10px; }
.price { color: #38bdf8; font-weight: 700; font-size: 18px; }
.add-btn { margin-top: auto; background: #38bdf8; color: #0f172a; border: none; padding: 9px; border-radius: 8px; font-weight: 600; cursor: pointer; }
""",
            },
            {
                "path": "app.js",
                "content": """const PRODUCTS = [
  { id: 1, name: "AeroBuds Pro", category: "audio", price: 149 },
  { id: 2, name: "PulseWatch X", category: "wearables", price: 229 },
  { id: 3, name: "StudioDAC Mini", category: "audio", price: 99 },
  { id: 4, name: "Titanium Band", category: "wearables", price: 59 },
];

let cart = [];
const grid = document.getElementById("product-grid");
const countEl = document.getElementById("cart-count");
const totalEl = document.getElementById("cart-total");

function renderProducts(cat = "all") {
  const list = cat === "all" ? PRODUCTS : PRODUCTS.filter((p) => p.category === cat);
  grid.innerHTML = list
    .map(
      (p) => `
      <article class="card">
        <h3>${p.name}</h3>
        <div class="price">$${p.price}</div>
        <button class="add-btn" onclick="addToCart(${p.id})">Add to Cart</button>
      </article>`
    )
    .join("");
}

window.addToCart = (id) => {
  const item = PRODUCTS.find((p) => p.id === id);
  if (!item) return;
  cart.push(item);
  countEl.textContent = String(cart.length);
  totalEl.textContent = String(cart.reduce((s, p) => s + p.price, 0));
};

document.querySelectorAll(".filter").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".filter").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    renderProducts(btn.dataset.cat);
  });
});

renderProducts();
""",
            },
        ],
    },
    {
        "id": "food_shop",
        "name": "Saffron & Ember Bistro",
        "description": "Warm artisanal restaurant & food shop menu with interactive order tray.",
        "files": [
            {
                "path": "index.html",
                "content": """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Saffron & Ember Bistro</title>
  <link rel="stylesheet" href="styles.css" />
</head>
<body>
  <header class="hero">
    <h1>Saffron &amp; Ember</h1>
    <p>Wood-fired plates, handmade pasta &amp; cold-pressed elixirs.</p>
  </header>
  <section class="layout">
    <div id="menu" class="menu"></div>
    <aside class="tray">
      <h2>Your Order</h2>
      <ul id="order-list"></ul>
      <div class="total">Total: $<span id="order-total">0.00</span></div>
      <button id="place-order" class="order-btn">Place Order</button>
    </aside>
  </section>
  <script src="app.js"></script>
</body>
</html>
""",
            },
            {
                "path": "styles.css",
                "content": """body { margin: 0; font-family: Georgia, serif; background: #1c1411; color: #fef3c7; }
.hero { padding: 32px 24px; text-align: center; background: linear-gradient(135deg, #451a03, #1c1411); border-bottom: 1px solid #78350f; }
.hero h1 { font-size: 32px; color: #fbbf24; margin-bottom: 6px; }
.layout { display: grid; grid-template-columns: 2fr 1fr; gap: 20px; padding: 24px; max-width: 960px; margin: 0 auto; }
.menu { display: grid; gap: 14px; }
.dish { background: #291d18; border: 1px solid #78350f; border-radius: 10px; padding: 14px 18px; display: flex; justify-content: space-between; align-items: center; }
.dish button { background: #f59e0b; color: #1c1411; border: none; padding: 8px 12px; border-radius: 6px; font-weight: bold; cursor: pointer; }
.tray { background: #291d18; border: 1px solid #78350f; border-radius: 10px; padding: 18px; height: fit-content; }
.tray ul { list-style: none; padding: 0; margin: 12px 0; display: grid; gap: 6px; }
.total { font-size: 18px; font-weight: bold; color: #fbbf24; margin-bottom: 12px; }
.order-btn { width: 100%; padding: 10px; background: #10b981; color: #052e16; border: none; border-radius: 8px; font-weight: bold; cursor: pointer; }
""",
            },
            {
                "path": "app.js",
                "content": """const DISHES = [
  { id: 1, name: "Truffle Mushroom Flatbread", price: 14.5 },
  { id: 2, name: "Saffron Risotto", price: 18.0 },
  { id: 3, name: "Charred Citrus Salmon", price: 22.5 },
  { id: 4, name: "Cardamom Iced Latte", price: 5.5 },
];

const order = [];
const menuEl = document.getElementById("menu");
const listEl = document.getElementById("order-list");
const totalEl = document.getElementById("order-total");

menuEl.innerHTML = DISHES.map(
  (d) => `<div class="dish"><div><strong>${d.name}</strong><div>$${d.price.toFixed(2)}</div></div><button onclick="addDish(${d.id})">+ Add</button></div>`
).join("");

window.addDish = (id) => {
  const dish = DISHES.find((d) => d.id === id);
  if (!dish) return;
  order.push(dish);
  listEl.innerHTML = order.map((item) => `<li>${item.name} — $${item.price.toFixed(2)}</li>`).join("");
  totalEl.textContent = order.reduce((s, d) => s + d.price, 0).toFixed(2);
};

document.getElementById("place-order").addEventListener("click", () => {
  if (!order.length) return alert("Add a dish first!");
  alert("Order sent to kitchen!");
  order.length = 0;
  listEl.innerHTML = "";
  totalEl.textContent = "0.00";
});
""",
            },
        ],
    },
    {
        "id": "portfolio",
        "name": "Developer Portfolio",
        "description": "Clean responsive engineering portfolio with project cards and contact form.",
        "files": [
            {
                "path": "index.html",
                "content": """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Alex Rivera — Software Engineer</title>
  <link rel="stylesheet" href="styles.css" />
</head>
<body>
  <main class="container">
    <section class="intro">
      <span class="badge">Available for 2026</span>
      <h1>Alex Rivera</h1>
      <p>Full-stack &amp; AI systems engineer building fast developer tools.</p>
    </section>
    <section class="projects">
      <h2>Selected Work</h2>
      <div id="project-cards" class="cards"></div>
    </section>
  </main>
  <script src="app.js"></script>
</body>
</html>
""",
            },
            {
                "path": "styles.css",
                "content": """body { margin: 0; font-family: Inter, system-ui, sans-serif; background: #09090b; color: #f4f4f5; }
.container { max-width: 820px; margin: 0 auto; padding: 48px 24px; }
.badge { display: inline-block; padding: 4px 10px; border-radius: 999px; background: #18181b; border: 1px solid #27272a; color: #a78bfa; font-size: 12px; }
h1 { font-size: 40px; margin: 12px 0 8px; }
.intro p { color: #a1a1aa; font-size: 18px; }
.projects { margin-top: 40px; }
.cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 16px; margin-top: 16px; }
.card { background: #18181b; border: 1px solid #27272a; border-radius: 12px; padding: 18px; }
.tag { display: inline-block; margin-top: 10px; font-size: 12px; color: #38bdf8; }
""",
            },
            {
                "path": "app.js",
                "content": """const PROJECTS = [
  { title: "Nebula IDE", desc: "Browser-native code editor with live sandbox.", stack: "TypeScript · FastAPI" },
  { title: "PulseDB", desc: "Embedded vector + SQLite hybrid memory engine.", stack: "Python · SQLite" },
  { title: "EdgeTrace", desc: "Zero-overhead distributed request profiler.", stack: "Rust · WebAssembly" },
];

document.getElementById("project-cards").innerHTML = PROJECTS.map(
  (p) => `<article class="card"><h3>${p.title}</h3><p>${p.desc}</p><span class="tag">${p.stack}</span></article>`
).join("");
""",
            },
        ],
    },
    {
        "id": "python_cli",
        "name": "Python CLI Toolkit",
        "description": "Runnable Python script with JSON config and clean argument/data processing.",
        "files": [
            {
                "path": "main.py",
                "content": """\"\"\"Python CLI Toolkit — runnable directly in the ULTRON Cloud IDE.\"\"\"

import json
from datetime import datetime, timezone


DEFAULT_CONFIG = {
    "app": "ultron-cli-toolkit",
    "version": "1.0.0",
    "tasks": ["lint", "benchmark", "summarize"],
}


def run_pipeline(config: dict) -> dict:
    results = []
    for idx, task in enumerate(config.get("tasks", []), start=1):
        results.append({"step": idx, "task": task, "status": "ok"})
    return {
        "app": config.get("app"),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "results": results,
    }


if __name__ == "__main__":
    summary = run_pipeline(DEFAULT_CONFIG)
    print(json.dumps(summary, indent=2))
""",
            },
            {
                "path": "config.json",
                "content": """{
  "app": "ultron-cli-toolkit",
  "version": "1.0.0",
  "tasks": [
    "lint",
    "benchmark",
    "summarize"
  ]
}
""",
            },
            {
                "path": "README.md",
                "content": """# Python CLI Toolkit

Click **Run Python** in the IDE to execute `main.py` inside the isolated Python sandbox.
""",
            },
        ],
    },
]


@router.get("/templates")
async def templates_endpoint() -> Dict[str, Any]:
    return {"templates": _TEMPLATES}


@router.get("/workspaces")
async def list_workspaces_endpoint() -> Dict[str, Any]:
    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.row_factory = sqlite3.Row
        _ensure_workspaces_table(conn)
        rows = conn.execute(
            "SELECT name, files_json, created_at, updated_at FROM ide_workspaces ORDER BY updated_at DESC"
        ).fetchall()

    workspaces: List[Dict[str, Any]] = []
    for row in rows:
        try:
            files = json.loads(row["files_json"])
        except json.JSONDecodeError:
            files = []
        workspaces.append(
            {
                "name": row["name"],
                "files": files,
                "file_count": len(files),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        )
    return {"workspaces": workspaces}


@router.post("/workspaces")
async def save_workspace_endpoint(payload: WorkspaceSaveRequest) -> Dict[str, Any]:
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Workspace name cannot be empty.")
    if len(name) > 120:
        raise HTTPException(status_code=400, detail="Workspace name must be 120 characters or fewer.")

    files_data = [{"path": f.path, "content": f.content} for f in payload.files]
    files_json = json.dumps(files_data, ensure_ascii=False)
    now = datetime.now(timezone.utc).isoformat()

    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        _ensure_workspaces_table(conn)
        conn.execute(
            """
            INSERT INTO ide_workspaces (name, files_json, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                files_json = excluded.files_json,
                updated_at = excluded.updated_at
            """,
            (name, files_json, now, now),
        )
        conn.commit()

    return {
        "ok": True,
        "workspace": {
            "name": name,
            "files": files_data,
            "file_count": len(files_data),
            "updated_at": now,
        },
    }


@router.delete("/workspaces/{name}")
async def delete_workspace_endpoint(name: str) -> Dict[str, Any]:
    clean_name = name.strip()
    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        _ensure_workspaces_table(conn)
        cur = conn.execute("DELETE FROM ide_workspaces WHERE name = ?", (clean_name,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail=f"Workspace '{clean_name}' not found.")

    return {"deleted": True, "name": clean_name}


def _ensure_ide_extra_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ide_extensions (
            id TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ide_mcp_servers (
            name TEXT PRIMARY KEY,
            url TEXT NOT NULL,
            auth_header TEXT DEFAULT '',
            description TEXT DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ide_agent_rules (
            id TEXT PRIMARY KEY,
            content TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )


class ExtensionsSaveRequest(BaseModel):
    extensions: Dict[str, bool]


class McpServerSaveRequest(BaseModel):
    name: str
    url: str
    auth_header: Optional[str] = ""
    description: Optional[str] = ""


class McpCallRequest(BaseModel):
    tool_name: str
    arguments: Dict[str, Any] = Field(default_factory=dict)


class RulesSaveRequest(BaseModel):
    content: str


def _validate_mcp_url(url: str) -> None:
    import ipaddress
    import socket
    from urllib.parse import urlparse
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail="MCP URL must use http:// or https://.")
    host = parsed.hostname.lower()
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith(".local"):
        raise HTTPException(status_code=400, detail="Local/private MCP URLs are blocked for cloud security.")
    try:
        for info in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80)):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                raise HTTPException(status_code=400, detail="Private/reserved IP addresses are blocked for MCP.")
    except HTTPException:
        raise
    except Exception:
        pass


def _mcp_rpc_request(url: str, auth_header: str, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
    import requests
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if auth_header:
        if ":" in auth_header:
            k, v = auth_header.split(":", 1)
            headers[k.strip()] = v.strip()
        else:
            headers["Authorization"] = f"Bearer {auth_header.strip()}"
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    resp = requests.post(url, json=payload, headers=headers, timeout=12)
    resp.raise_for_status()
    return resp.json()


@router.get("/extensions")
async def get_ide_extensions() -> Dict[str, Any]:
    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        _ensure_ide_extra_tables(conn)
        rows = conn.execute("SELECT id, enabled FROM ide_extensions").fetchall()
    return {"extensions": {r[0]: bool(r[1]) for r in rows}}


@router.post("/extensions")
async def save_ide_extensions(payload: ExtensionsSaveRequest) -> Dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        _ensure_ide_extra_tables(conn)
        for ext_id, enabled in payload.extensions.items():
            conn.execute(
                "INSERT INTO ide_extensions (id, enabled, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled, updated_at=excluded.updated_at",
                (str(ext_id)[:64], 1 if enabled else 0, now),
            )
        conn.commit()
    return {"ok": True, "count": len(payload.extensions)}


@router.get("/mcp")
async def list_mcp_servers() -> Dict[str, Any]:
    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        _ensure_ide_extra_tables(conn)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT name, url, description, updated_at FROM ide_mcp_servers ORDER BY name").fetchall()
    return {"servers": [dict(r) for r in rows]}


@router.post("/mcp")
async def save_mcp_server(payload: McpServerSaveRequest) -> Dict[str, Any]:
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="MCP server name is required.")
    _validate_mcp_url(payload.url)
    now = datetime.now(timezone.utc).isoformat()
    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        _ensure_ide_extra_tables(conn)
        conn.execute(
            "INSERT INTO ide_mcp_servers (name, url, auth_header, description, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET url=excluded.url, auth_header=excluded.auth_header, "
            "description=excluded.description, updated_at=excluded.updated_at",
            (name[:64], payload.url.strip(), (payload.auth_header or "").strip(), (payload.description or "").strip()[:200], now),
        )
        conn.commit()
    return {"ok": True, "name": name}


@router.delete("/mcp/{name}")
async def delete_mcp_server(name: str) -> Dict[str, Any]:
    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        _ensure_ide_extra_tables(conn)
        cur = conn.execute("DELETE FROM ide_mcp_servers WHERE name = ?", (name.strip(),))
        conn.commit()
    return {"deleted": cur.rowcount > 0}


@router.post("/mcp/{name}/tools")
async def list_mcp_tools(name: str) -> Dict[str, Any]:
    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        _ensure_ide_extra_tables(conn)
        row = conn.execute("SELECT url, auth_header FROM ide_mcp_servers WHERE name = ?", (name.strip(),)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"MCP server '{name}' not found.")
    _validate_mcp_url(row[0])
    try:
        res = _mcp_rpc_request(row[0], row[1] or "", "tools/list", {})
        tools = (res.get("result") or {}).get("tools") or []
        return {"ok": True, "name": name, "tools": tools}
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"MCP connection failed: {err}")


@router.post("/mcp/{name}/call")
async def call_mcp_tool(name: str, payload: McpCallRequest) -> Dict[str, Any]:
    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        _ensure_ide_extra_tables(conn)
        row = conn.execute("SELECT url, auth_header FROM ide_mcp_servers WHERE name = ?", (name.strip(),)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"MCP server '{name}' not found.")
    _validate_mcp_url(row[0])
    try:
        res = _mcp_rpc_request(
            row[0],
            row[1] or "",
            "tools/call",
            {"name": payload.tool_name, "arguments": payload.arguments or {}},
        )
        return {"ok": True, "result": res.get("result", res)}
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"MCP tool call failed: {err}")


@router.get("/rules")
async def get_ide_rules() -> Dict[str, Any]:
    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        _ensure_ide_extra_tables(conn)
        row = conn.execute("SELECT content, updated_at FROM ide_agent_rules WHERE id = 'default'").fetchone()
    return {"content": row[0] if row else "", "updated_at": row[1] if row else ""}


@router.post("/rules")
async def save_ide_rules(payload: RulesSaveRequest) -> Dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        _ensure_ide_extra_tables(conn)
        conn.execute(
            "INSERT INTO ide_agent_rules (id, content, updated_at) VALUES ('default', ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET content=excluded.content, updated_at=excluded.updated_at",
            (payload.content[:8000], now),
        )
        conn.commit()
    return {"ok": True, "updated_at": now}


@router.get("/openvsx/search")
async def search_openvsx_extensions(q: str = "", size: int = 8) -> Dict[str, Any]:
    """Search the real Open VSX Registry API for installable VS Code extensions."""
    import requests
    query = (q or "").strip()
    if not query:
        return {"query": "", "extensions": []}
    size = max(1, min(int(size or 8), 20))
    try:
        resp = requests.get(
            "https://open-vsx.org/api/-/search",
            params={"query": query, "size": size},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        items = []
        for ext in (data.get("extensions") or []):
            ns = ext.get("namespace") or ""
            name = ext.get("name") or ""
            items.append({
                "id": f"{ns}.{name}".strip("."),
                "name": ext.get("displayName") or name,
                "publisher": ns,
                "version": ext.get("version") or "",
                "description": (ext.get("description") or "")[:140],
                "downloads": ext.get("downloadCount") or 0,
                "icon": (ext.get("files") or {}).get("icon") or "",
                "url": f"https://open-vsx.org/extension/{ns}/{name}" if ns and name else "https://open-vsx.org/",
            })
        return {"query": query, "extensions": items}
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"Open VSX search failed: {err}")


# ---------------- MULTI-LANGUAGE ONLINE COMPILER ----------------
_WANDBOX_COMPILERS: Dict[str, str] = {
    "python": "cpython-head",
    "c": "gcc-head-c",
    "cpp": "gcc-head",
    "java": "openjdk-jdk-22+36",
    "javascript": "nodejs-20.17.0",
    "typescript": "typescript-5.6.2",
    "php": "php-8.3.12",
    "go": "go-1.27.4",
    "rust": "rust-1.100.0",
    "csharp": "mono-6.12.0.199",
    "sql": "sqlite-3.46.1",
    "bash": "bash",
    "ruby": "ruby-4.0.2",
    "swift": "swift-6.0.1",
    "scala": "scala-3.5.1",
    "r": "r-4.4.1",
    "lua": "lua-5.4.7",
    "perl": "perl-5.44.0",
    "haskell": "ghc-9.10.1",
    "zig": "zig-head",
    "julia": "julia-1.10.5",
    "elixir": "elixir-1.17.3",
    "erlang": "erlang-27.1",
    "nim": "nim-2.4.2",
    "ocaml": "ocaml-5.2.0",
    "pascal": "fpc-3.2.2",
    "d": "dmd-2.109.1",
    "crystal": "crystal-1.13.3",
    "lisp": "clisp-2.49",
    "groovy": "groovy-4.0.23",
}

_LANG_ALIASES: Dict[str, str] = {
    "py": "python", "python3": "python", "python": "python",
    "c": "c", "h": "c",
    "c++": "cpp", "cc": "cpp", "cxx": "cpp", "cpp": "cpp", "hpp": "cpp",
    "java": "java",
    "js": "javascript", "node": "javascript", "nodejs": "javascript", "mjs": "javascript", "javascript": "javascript",
    "ts": "typescript", "tsx": "typescript", "typescript": "typescript",
    "php": "php",
    "go": "go", "golang": "go",
    "rs": "rust", "rust": "rust",
    "cs": "csharp", "c#": "csharp", "csharp": "csharp",
    "sql": "sql", "sqlite": "sql",
    "sh": "bash", "shell": "bash", "zsh": "bash", "bash": "bash",
    "rb": "ruby", "ruby": "ruby",
    "swift": "swift",
    "scala": "scala",
    "r": "r",
    "lua": "lua",
    "pl": "perl", "perl": "perl",
    "hs": "haskell", "haskell": "haskell",
    "zig": "zig",
    "jl": "julia", "julia": "julia",
    "ex": "elixir", "elixir": "elixir",
    "erl": "erlang", "erlang": "erlang",
    "nim": "nim",
    "ml": "ocaml", "ocaml": "ocaml",
    "pas": "pascal", "pascal": "pascal",
    "d": "d",
    "cr": "crystal", "crystal": "crystal",
    "lisp": "lisp", "cl": "lisp",
    "groovy": "groovy",
}


class CompileRequest(BaseModel):
    language: str
    code: str
    stdin: str = ""


def _run_local_python_stdin(code: str, stdin_data: str = "") -> Dict[str, Any]:
    start = time.perf_counter()
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", code],
            input=stdin_data or "",
            capture_output=True,
            text=True,
            timeout=6,
            env={"PYTHONIOENCODING": "utf-8"},
        )
        return {
            "ok": proc.returncode == 0,
            "runner": "local",
            "language": "python",
            "compiler": f"python {sys.version.split()[0]}",
            "stdout": _cap_output(proc.stdout),
            "stderr": _cap_output(proc.stderr),
            "exit_code": proc.returncode,
            "elapsed_ms": int((time.perf_counter() - start) * 1000),
        }
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "runner": "local",
            "language": "python",
            "compiler": f"python {sys.version.split()[0]}",
            "stdout": "",
            "stderr": "Execution timed out (6s limit).",
            "exit_code": 124,
            "elapsed_ms": 6000,
        }


def _run_wandbox(lang: str, code: str, stdin_data: str = "") -> Dict[str, Any]:
    import requests
    compiler = _WANDBOX_COMPILERS.get(lang)
    if not compiler:
        raise HTTPException(status_code=400, detail=f"Unsupported language '{lang}'.")
    # Wandbox compiles Java as prog.java — non-public class or matching Main works best
    payload_code = code
    if lang == "java":
        payload_code = re.sub(r"\bpublic\s+class\s+", "class ", code)
    start = time.perf_counter()
    resp = requests.post(
        "https://wandbox.org/api/compile.json",
        json={
            "compiler": compiler,
            "code": payload_code,
            "stdin": stdin_data or "",
            "save": False,
        },
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()
    exit_code = int(str(data.get("status") or "0") or 0) if str(data.get("status") or "").lstrip("-").isdigit() else 1
    comp_err = (data.get("compiler_error") or "").strip()
    prog_err = (data.get("program_error") or "").strip()
    stderr_combined = "\n".join(p for p in (comp_err, prog_err) if p)
    stdout_text = data.get("program_output") or ""
    if not stdout_text and not stderr_combined and data.get("compiler_output"):
        stdout_text = data.get("compiler_output") or ""
    return {
        "ok": exit_code == 0 and not comp_err,
        "runner": "wandbox",
        "language": lang,
        "compiler": compiler,
        "stdout": _cap_output(stdout_text),
        "stderr": _cap_output(stderr_combined),
        "exit_code": exit_code,
        "elapsed_ms": int((time.perf_counter() - start) * 1000),
    }


@router.get("/compile/languages")
async def list_compile_languages() -> Dict[str, Any]:
    return {
        "languages": sorted(_WANDBOX_COMPILERS.keys()),
        "compilers": _WANDBOX_COMPILERS,
        "aliases": _LANG_ALIASES,
    }


@router.post("/compile")
async def compile_and_run(payload: CompileRequest) -> Dict[str, Any]:
    raw_lang = (payload.language or "").strip().lower()
    lang = _LANG_ALIASES.get(raw_lang, raw_lang)
    code = payload.code or ""
    if not code.strip():
        raise HTTPException(status_code=400, detail="Code cannot be empty.")
    if len(code) > 64000:
        raise HTTPException(status_code=400, detail="Code exceeds 64 KB limit.")
    if lang == "python":
        return await asyncio.to_thread(_run_local_python_stdin, code, payload.stdin or "")
    if lang not in _WANDBOX_COMPILERS:
        raise HTTPException(
            status_code=400,
            detail=f"Language '{raw_lang}' is not supported for compiling. Supported: {', '.join(sorted(_WANDBOX_COMPILERS.keys()))}",
        )
    try:
        return await asyncio.to_thread(_run_wandbox, lang, code, payload.stdin or "")
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"Remote compiler error ({lang}): {err}")


def create_ide_router(require_auth: Optional[Callable[..., Any]] = None) -> APIRouter:
    """Return an APIRouter mounted at /api/ide, optionally protected by require_auth."""
    if require_auth is None:
        return router
    protected = APIRouter(dependencies=[Depends(require_auth)])
    protected.include_router(router)
    return protected
