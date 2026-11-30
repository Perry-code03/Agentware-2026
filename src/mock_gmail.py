"""SQLite-backed Mock Gmail Sandbox for zero-credential demos and unattended runs."""

import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from src.mock_bills import MockKind, build_template

from src.schemas import RawEmail


_SCHEMA = """
CREATE TABLE IF NOT EXISTS mock_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mode TEXT NOT NULL DEFAULT 'real' CHECK (mode IN ('mock', 'real'))
);
INSERT OR IGNORE INTO mock_settings (id, mode) VALUES (1, 'real');
CREATE TABLE IF NOT EXISTS mock_inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    sender TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    attachment_name TEXT NOT NULL DEFAULT '',
    attachment_text TEXT NOT NULL DEFAULT '',
    is_html INTEGER NOT NULL DEFAULT 0,
    seen INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mock_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vendor TEXT NOT NULL,
    recipient TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def default_db_path() -> Path:
    configured = os.getenv("MOCK_GMAIL_DB", "").strip()
    return Path(configured) if configured else Path("mock_gmail.db")


def _connect(path: Path | None = None) -> sqlite3.Connection:
    db = path or default_db_path()
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    return conn


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def get_mode(path: Path | None = None) -> Literal["mock", "real"]:
    db = path or default_db_path()
    if not db.exists():
        return "real"
    with closing(_connect(db)) as conn:
        row = conn.execute("SELECT mode FROM mock_settings WHERE id = 1").fetchone()
        return "mock" if row and row["mode"] == "mock" else "real"


def is_mock_mode(path: Path | None = None) -> bool:
    return get_mode(path) == "mock"


def set_mode(mode: Literal["mock", "real"], path: Path | None = None) -> Literal["mock", "real"]:
    if mode not in ("mock", "real"):
        raise ValueError("Mode must be 'mock' or 'real'")
    with closing(_connect(path)) as conn, conn:
        conn.execute("UPDATE mock_settings SET mode = ? WHERE id = 1", (mode,))
    return mode


def has_unseen(path: Path | None = None) -> bool:
    db = path or default_db_path()
    if not db.exists():
        return False
    with closing(_connect(db)) as conn:
        row = conn.execute("SELECT 1 FROM mock_inbox WHERE seen = 0 LIMIT 1").fetchone()
        return row is not None


def enqueue_mock_bill(kind: MockKind, path: Path | None = None) -> dict:
    tpl = build_template(kind)
    created = _now()
    with closing(_connect(path)) as conn, conn:
        cur = conn.execute(
            """
            INSERT INTO mock_inbox
                (message_id, sender, subject, body, attachment_name, attachment_text, is_html, seen, created_at)
            VALUES (?, ?, ?, ?, ?, '', ?, 0, ?)
            """,
            (
                tpl["message_id"], tpl["sender"], tpl["subject"], tpl["body"],
                tpl["attachment_name"], int(tpl["is_html"]), created,
            ),
        )
        row_id = cur.lastrowid
    return {
        "id": row_id,
        "message_id": tpl["message_id"],
        "sender": tpl["sender"],
        "subject": tpl["subject"],
        "attachment_name": tpl["attachment_name"],
        "seen": False,
        "created_at": created,
    }


def mark_seen(message_id: str, path: Path | None = None) -> None:
    db = path or default_db_path()
    if not db.exists():
        return
    with closing(_connect(db)) as conn, conn:
        conn.execute("UPDATE mock_inbox SET seen = 1 WHERE message_id = ?", (message_id,))


def fetch_unseen(
    *, is_processed=None, limit: int = 10, path: Path | None = None, mark_seen_on_fetch: bool = False,
) -> list[RawEmail]:
    db = path or default_db_path()
    if not db.exists():
        return []
    emails: list[RawEmail] = []
    seen_ids: list[int] = []
    with closing(_connect(db)) as conn, conn:
        rows = conn.execute("SELECT * FROM mock_inbox WHERE seen = 0 ORDER BY id")
        for row in rows:
            if is_processed and is_processed(row["message_id"]):
                seen_ids.append(row["id"])
                continue
            emails.append(
                RawEmail(
                    mock_mailbox=db.resolve(),
                    message_id=row["message_id"],
                    sender=row["sender"],
                    subject=row["subject"],
                    body=row["body"],
                    attachment_text=row["attachment_text"],
                    is_html=bool(row["is_html"]),
                )
            )
            if mark_seen_on_fetch:
                seen_ids.append(row["id"])
            if len(emails) >= limit:
                break
        if seen_ids:
            conn.executemany("UPDATE mock_inbox SET seen = 1 WHERE id = ?", [(i,) for i in seen_ids])
    return emails


def save_mock_draft(
    vendor: str, recipient: str, subject: str, body: str, path: Path | None = None,
) -> dict:
    created = _now()
    with closing(_connect(path)) as conn, conn:
        cur = conn.execute(
            "INSERT INTO mock_drafts (vendor, recipient, subject, body, created_at) VALUES (?, ?, ?, ?, ?)",
            (vendor, recipient, subject, body, created),
        )
        row_id = cur.lastrowid
    return {
        "id": row_id, "vendor": vendor, "recipient": recipient,
        "subject": subject, "body": body, "created_at": created,
    }


def snapshot(path: Path | None = None) -> dict:
    db = path or default_db_path()
    if not db.exists():
        return {"mode": "real", "inbox": [], "drafts": []}
    with closing(_connect(db)) as conn:
        mode = get_mode(db)
        inbox = [
            {
                "id": r["id"], "message_id": r["message_id"], "sender": r["sender"],
                "subject": r["subject"], "attachment_name": r["attachment_name"],
                "seen": bool(r["seen"]), "created_at": r["created_at"],
            }
            for r in conn.execute("SELECT * FROM mock_inbox ORDER BY id DESC LIMIT 20")
        ]
        drafts = [
            {
                "id": r["id"], "vendor": r["vendor"], "recipient": r["recipient"],
                "subject": r["subject"], "body": r["body"], "created_at": r["created_at"],
            }
            for r in conn.execute("SELECT * FROM mock_drafts ORDER BY id DESC LIMIT 20")
        ]
    return {"mode": mode, "inbox": inbox, "drafts": drafts}


def clear_sandbox(path: Path | None = None) -> None:
    db = path or default_db_path()
    if not db.exists():
        return
    with closing(_connect(db)) as conn, conn:
        conn.execute("DELETE FROM mock_inbox")
        conn.execute("DELETE FROM mock_drafts")
