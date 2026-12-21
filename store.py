"""SQLite storage for users, tickets, messages and events."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

STATUSES = {
    "received": "📥 已受理",
    "triaged": "🔎 已分析待处理",
    "in_progress": "🛠️ 处理中",
    "waiting_user": "💬 等待补充",
    "fixed": "✅ 已修复待确认",
    "closed": "🏁 已关闭",
    "duplicate": "🔁 重复工单",
    "rejected": "🚫 无法受理",
}
OPEN_STATUSES = ("received", "triaged", "in_progress", "waiting_user", "fixed")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS users (
                    tg_id INTEGER PRIMARY KEY,
                    username TEXT DEFAULT '',
                    first_name TEXT DEFAULT '',
                    language TEXT DEFAULT '',
                    is_blocked INTEGER DEFAULT 0,
                    first_seen TEXT,
                    last_seen TEXT
                );
                CREATE TABLE IF NOT EXISTS tickets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT UNIQUE NOT NULL,
                    user_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'received',
                    category TEXT DEFAULT 'other',
                    severity TEXT DEFAULT 'P2',
                    version TEXT DEFAULT 'unknown',
                    title TEXT DEFAULT '',
                    raw_text TEXT DEFAULT '',
                    analysis_json TEXT DEFAULT '{}',
                    duplicate_of INTEGER,
                    created_at TEXT,
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS ticket_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id INTEGER NOT NULL,
                    author TEXT NOT NULL,          -- user / admin / system
                    author_id INTEGER DEFAULT 0,
                    kind TEXT DEFAULT 'text',      -- text/photo/video/document/voice
                    text TEXT DEFAULT '',
                    file_id TEXT DEFAULT '',
                    tg_message_id INTEGER DEFAULT 0,
                    created_at TEXT
                );
                CREATE TABLE IF NOT EXISTS ticket_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id INTEGER NOT NULL,
                    actor TEXT NOT NULL,
                    event TEXT NOT NULL,
                    detail TEXT DEFAULT '',
                    created_at TEXT
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    user_id INTEGER PRIMARY KEY,
                    state TEXT DEFAULT 'idle',
                    ticket_id INTEGER DEFAULT 0,
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS processed_updates (
                    update_id INTEGER PRIMARY KEY,
                    processed_at TEXT
                );
                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY,
                    value TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    ticket_id INTEGER DEFAULT 0,
                    text TEXT NOT NULL,
                    created_at TEXT,
                    sent_at TEXT DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_tickets_user ON tickets(user_id, id DESC);
                CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status, id DESC);
                CREATE INDEX IF NOT EXISTS idx_msgs_ticket ON ticket_messages(ticket_id, id);
                """
            )
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(tickets)")}
            if "source" not in columns:
                self._conn.execute(
                    "ALTER TABLE tickets ADD COLUMN source TEXT DEFAULT 'private'")
            if "group_title" not in columns:
                self._conn.execute(
                    "ALTER TABLE tickets ADD COLUMN group_title TEXT DEFAULT ''")

    # -- users ------------------------------------------------------------
    def upsert_user(self, tg_id: int, username: str, first_name: str, language: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO users (tg_id, username, first_name, language, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(tg_id) DO UPDATE SET
                    username=excluded.username, first_name=excluded.first_name,
                    language=excluded.language, last_seen=excluded.last_seen
                """,
                (tg_id, username or "", first_name or "", language or "", now_iso(), now_iso()),
            )

    def is_blocked(self, tg_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT is_blocked FROM users WHERE tg_id=?", (tg_id,)
            ).fetchone()
        return bool(row and row["is_blocked"])

    def set_blocked(self, tg_id: int, blocked: bool) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE users SET is_blocked=? WHERE tg_id=?", (1 if blocked else 0, tg_id)
            )

    # -- kv / offsets ------------------------------------------------------
    def kv_get(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def kv_set(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def mark_processed(self, update_id: int) -> bool:
        """Return True if this update was already processed (idempotency)."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO processed_updates(update_id, processed_at) VALUES(?,?)",
                (update_id, now_iso()),
            )
            return cur.rowcount == 0

    # -- sessions ----------------------------------------------------------
    def get_session(self, user_id: int) -> tuple[str, int]:
        with self._lock:
            row = self._conn.execute(
                "SELECT state, ticket_id FROM sessions WHERE user_id=?", (user_id,)
            ).fetchone()
        return (row["state"], row["ticket_id"]) if row else ("idle", 0)

    def set_session(self, user_id: int, state: str, ticket_id: int = 0) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO sessions(user_id,state,ticket_id,updated_at) VALUES(?,?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET state=excluded.state,
                    ticket_id=excluded.ticket_id, updated_at=excluded.updated_at
                """,
                (user_id, state, ticket_id, now_iso()),
            )

    # -- tickets -----------------------------------------------------------
    def create_ticket(self, user_id: int, raw_text: str, analysis: dict,
                      source: str = "private", group_title: str = "") -> dict:
        today = datetime.now(timezone.utc).strftime("%Y%m%d")
        with self._lock, self._conn:
            for _ in range(5):
                count = self._conn.execute(
                    "SELECT COUNT(*) AS c FROM tickets WHERE code LIKE ?", (f"CSX-{today}-%",)
                ).fetchone()["c"]
                code = f"CSX-{today}-{count + 1:04d}"
                try:
                    cur = self._conn.execute(
                        """
                        INSERT INTO tickets(code,user_id,status,category,severity,version,
                                            title,raw_text,analysis_json,created_at,updated_at,
                                            source,group_title)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            code, user_id, "triaged",
                            analysis.get("category", "other"),
                            analysis.get("severity", "P2"),
                            analysis.get("version", "unknown"),
                            analysis.get("summary", "")[:80],
                            raw_text[:4000],
                            json.dumps(analysis, ensure_ascii=False),
                            now_iso(), now_iso(),
                            source, (group_title or "")[:120],
                        ),
                    )
                    ticket_id = cur.lastrowid
                    break
                except sqlite3.IntegrityError:
                    continue
            else:
                raise RuntimeError("could not allocate ticket code")
            self._conn.execute(
                "INSERT INTO ticket_events(ticket_id,actor,event,detail,created_at) VALUES(?,?,?,?,?)",
                (ticket_id, "system", "created", "工单创建并完成自动分析", now_iso()),
            )
        return self.get_ticket(ticket_id)

    def get_ticket(self, ticket_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
        return dict(row) if row else None

    def get_ticket_by_code(self, code: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tickets WHERE code=?", (code.strip().upper(),)
            ).fetchone()
        return dict(row) if row else None

    def find_ticket_by_tg_message(self, user_id: int, tg_message_id: int) -> dict | None:
        """Idempotency guard: a redelivered Telegram message maps to its ticket."""
        if not tg_message_id:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT t.* FROM tickets t
                JOIN ticket_messages m ON m.ticket_id = t.id
                WHERE m.author_id=? AND m.tg_message_id=? ORDER BY t.id ASC LIMIT 1
                """,
                (user_id, tg_message_id),
            ).fetchone()
        return dict(row) if row else None

    def list_user_tickets(self, user_id: int, limit: int = 10) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tickets WHERE user_id=? ORDER BY id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_open_tickets(self, limit: int = 20) -> list[dict]:
        marks = ",".join("?" * len(OPEN_STATUSES))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM tickets WHERE status IN ({marks}) ORDER BY id DESC LIMIT ?",
                (*OPEN_STATUSES, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def recent_open_tickets(self, days: int = 30, limit: int = 200) -> list[dict]:
        marks = ",".join("?" * len(OPEN_STATUSES))
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM tickets WHERE status IN ({marks})
                AND created_at >= datetime('now', ?) ORDER BY id DESC LIMIT ?
                """,
                (*OPEN_STATUSES, f"-{days} days", limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_ticket(self, ticket_id: int, **fields) -> None:
        allowed = {"status", "category", "severity", "version", "title", "duplicate_of"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return
        sets["updated_at"] = now_iso()
        clause = ", ".join(f"{k}=?" for k in sets)
        with self._lock, self._conn:
            self._conn.execute(
                f"UPDATE tickets SET {clause} WHERE id=?", (*sets.values(), ticket_id)
            )

    def set_status(self, ticket_id: int, status: str, actor: str, detail: str = "") -> None:
        self.update_ticket(ticket_id, status=status)
        self.add_event(ticket_id, actor, f"status:{status}", detail or STATUSES.get(status, status))

    # -- messages & events --------------------------------------------------
    def add_message(self, ticket_id: int, author: str, author_id: int, kind: str,
                    text: str = "", file_id: str = "", tg_message_id: int = 0) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO ticket_messages(ticket_id,author,author_id,kind,text,file_id,tg_message_id,created_at)
                VALUES(?,?,?,?,?,?,?,?)
                """,
                (ticket_id, author, author_id, kind, text[:4000], file_id, tg_message_id, now_iso()),
            )
            self._conn.execute(
                "UPDATE tickets SET updated_at=? WHERE id=?", (now_iso(), ticket_id)
            )

    def list_messages(self, ticket_id: int, limit: int = 30) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ticket_messages WHERE ticket_id=? ORDER BY id ASC LIMIT ?",
                (ticket_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def add_event(self, ticket_id: int, actor: str, event: str, detail: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO ticket_events(ticket_id,actor,event,detail,created_at) VALUES(?,?,?,?,?)",
                (ticket_id, actor, event, detail[:500], now_iso()),
            )

    def list_events(self, ticket_id: int, limit: int = 8) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ticket_events WHERE ticket_id=? ORDER BY id DESC LIMIT ?",
                (ticket_id, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]


    # -- outbox (Muse / botctl -> user private notifications) ----------------
    def enqueue_outbox(self, user_id: int, ticket_id: int, text: str) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO outbox(user_id,ticket_id,text,created_at) VALUES(?,?,?,?)",
                (user_id, ticket_id, text[:3500], now_iso()),
            )
            return int(cur.lastrowid)

    def fetch_unsent_outbox(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM outbox WHERE sent_at='' ORDER BY id ASC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_outbox_sent(self, outbox_id: int) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE outbox SET sent_at=? WHERE id=?", (now_iso(), outbox_id)
            )

    def tickets_after(self, ticket_id: int, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tickets WHERE id>? ORDER BY id ASC LIMIT ?",
                (ticket_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # -- stats --------------------------------------------------------------
    def stats(self) -> dict:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS c FROM tickets GROUP BY status"
            ).fetchall()
            total_users = self._conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        return {"by_status": {r["status"]: r["c"] for r in rows}, "users": total_users}

    def count_recent_tickets(self, user_id: int, minutes: int = 10) -> int:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS c FROM tickets WHERE user_id=?
                AND created_at >= datetime('now', ?)
                """,
                (user_id, f"-{minutes} minutes"),
            ).fetchone()
        return row["c"]
