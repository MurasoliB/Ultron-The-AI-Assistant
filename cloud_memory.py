"""
cloud_memory.py — Lightweight Semantic Memory & Knowledge Graph (Cerebro) for Cloud ULTRON.

Uses pure Python stdlib + SQLite (zero heavy ML/vector DB packages) to provide:
1. Persistent fact/note storage with category tags and timestamps.
2. Fast TF-IDF cosine-similarity semantic recall for relevant past knowledge.
3. Clean REST-friendly list/add/search/delete helpers for cloud_server.py.
"""

from __future__ import annotations

import math
import os
import re
import sqlite3
import threading
import time
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Dict, List, Optional

_DB_PATH = Path(os.getenv("ULTRON_MEMORY_DB", Path(__file__).resolve().parent / "memory" / "cerebro.db"))
_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
_STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "you", "your", "are", "was",
    "were", "have", "has", "had", "not", "but", "what", "when", "where", "how",
    "who", "can", "will", "just", "from", "into", "about", "like", "then",
    "they", "them", "been", "being", "also", "some", "more", "very",
}

_lock = threading.RLock()


def _tokenize(text: str) -> List[str]:
    return [t for t in _TOKEN_RE.findall((text or "").lower()) if t not in _STOPWORDS]


class CerebroMemory:
    """SQLite-backed semantic memory with TF-IDF cosine similarity recall."""

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path) if db_path else _DB_PATH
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
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS memories (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        content TEXT NOT NULL UNIQUE,
                        category TEXT NOT NULL DEFAULT 'general',
                        created_at REAL NOT NULL,
                        access_count INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS chat_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT NOT NULL DEFAULT 'default',
                        role TEXT NOT NULL,
                        content TEXT NOT NULL,
                        hud_mode TEXT NOT NULL DEFAULT 'CORE',
                        created_at REAL NOT NULL
                    )
                    """
                )
                conn.commit()

    def append_chat_message(
        self,
        role: str,
        content: str,
        session_id: str = "default",
        hud_mode: str = "CORE",
    ) -> Dict:
        text = (content or "").strip()
        if not text:
            return {}
        now = time.time()
        with _lock:
            with closing(self._connect()) as conn:
                cur = conn.execute(
                    """
                    INSERT INTO chat_history (session_id, role, content, hud_mode, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (session_id or "default", role, text, hud_mode or "CORE", now),
                )
                conn.commit()
                return {
                    "id": cur.lastrowid,
                    "session_id": session_id or "default",
                    "role": role,
                    "content": text,
                    "hud_mode": hud_mode or "CORE",
                    "created_at": now,
                }

    def get_chat_history(self, session_id: str = "default", limit: int = 60) -> List[Dict]:
        with _lock:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    """
                    SELECT id, session_id, role, content, hud_mode, created_at
                    FROM chat_history
                    WHERE session_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (session_id or "default", max(1, min(limit, 200))),
                ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def list_chat_sessions(self, limit: int = 40) -> List[Dict]:
        with _lock:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    """
                    SELECT
                        session_id,
                        COUNT(*) AS message_count,
                        MIN(created_at) AS started_at,
                        MAX(created_at) AS updated_at,
                        (
                            SELECT content FROM chat_history ch2
                            WHERE ch2.session_id = ch1.session_id AND ch2.role = 'user'
                            ORDER BY ch2.id ASC LIMIT 1
                        ) AS title
                    FROM chat_history ch1
                    GROUP BY session_id
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (max(1, min(limit, 100)),),
                ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["title"] = (item.get("title") or "Untitled Session")[:70]
            out.append(item)
        return out

    def clear_chat_history(self, session_id: str = "default") -> int:
        with _lock:
            with closing(self._connect()) as conn:
                cur = conn.execute(
                    "DELETE FROM chat_history WHERE session_id = ?",
                    (session_id or "default",),
                )
                conn.commit()
                return int(cur.rowcount)

    def add(self, content: str, category: str = "general") -> Dict:
        text = (content or "").strip()
        if not text:
            raise ValueError("Memory content cannot be empty.")
        cat = (category or "general").strip().lower()[:40]
        now = time.time()
        with _lock:
            with closing(self._connect()) as conn:
                conn.execute(
                    """
                    INSERT INTO memories (content, category, created_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(content) DO UPDATE SET category = excluded.category
                    """,
                    (text, cat, now),
                )
                row = conn.execute(
                    "SELECT id, content, category, created_at, access_count FROM memories WHERE content = ?",
                    (text,),
                ).fetchone()
                conn.commit()
        return dict(row)

    def delete(self, memory_id: int) -> bool:
        with _lock:
            with closing(self._connect()) as conn:
                cur = conn.execute("DELETE FROM memories WHERE id = ?", (int(memory_id),))
                conn.commit()
                return cur.rowcount > 0

    def list_all(self, limit: int = 100) -> List[Dict]:
        with _lock:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    "SELECT id, content, category, created_at, access_count "
                    "FROM memories ORDER BY created_at DESC LIMIT ?",
                    (max(1, min(limit, 500)),),
                ).fetchall()
        return [dict(r) for r in rows]

    def count(self) -> int:
        with _lock:
            with closing(self._connect()) as conn:
                row = conn.execute("SELECT COUNT(*) FROM memories").fetchone()
                return int(row[0]) if row else 0

    def recall(self, query: str, top_k: int = 5) -> List[Dict]:
        limit_k = max(1, min(int(top_k), 100))
        q_tokens = _tokenize(query)
        rows = self.list_all(limit=500)
        if not rows:
            return []
        if not q_tokens:
            return rows[:limit_k]

        docs_tokens = [_tokenize(f"{r['category']} {r['content']}") for r in rows]
        n_docs = len(docs_tokens)
        df: Counter = Counter()
        for toks in docs_tokens:
            for term in set(toks):
                df[term] += 1

        def _tfidf_vec(tokens: List[str]) -> Dict[str, float]:
            tf = Counter(tokens)
            total = max(1, len(tokens))
            vec = {}
            for term, count in tf.items():
                idf = math.log((n_docs + 1.0) / (df.get(term, 0) + 1.0)) + 1.0
                vec[term] = (count / total) * idf
            return vec

        def _cosine(a: Dict[str, float], b: Dict[str, float]) -> float:
            dot = sum(v * b.get(k, 0.0) for k, v in a.items())
            if dot <= 0:
                return 0.0
            na = math.sqrt(sum(v * v for v in a.values()))
            nb = math.sqrt(sum(v * v for v in b.values()))
            return dot / (na * nb) if na and nb else 0.0

        q_vec = _tfidf_vec(q_tokens)
        scored = []
        for row, toks in zip(rows, docs_tokens):
            score = _cosine(q_vec, _tfidf_vec(toks))
            if score > 0:
                scored.append((score, row))

        scored.sort(key=lambda item: item[0], reverse=True)
        return [
            {**row, "score": round(score, 4)}
            for score, row in scored[:limit_k]
        ]

    def context_block(self, query: str, top_k: int = 5) -> str:
        hits = self.recall(query, top_k=top_k)
        if not hits:
            return ""
        lines = ["[CEREBRO SEMANTIC MEMORY]"]
        for h in hits:
            lines.append(f"- ({h['category']}) {h['content']}")
        return "\n".join(lines)


cerebro = CerebroMemory()
