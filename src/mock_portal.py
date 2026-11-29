"""Sandboxed Local Renewal Switch Portal (paused before Submit/Pay per MAX_AUTO_SPEND=0)."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse

_SCHEMA = """
CREATE TABLE IF NOT EXISTS staged_switches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    vendor TEXT NOT NULL,
    current_plan TEXT NOT NULL,
    current_monthly REAL NOT NULL,
    target_provider TEXT NOT NULL,
    target_plan TEXT NOT NULL,
    target_monthly REAL NOT NULL,
    currency TEXT NOT NULL,
    annual_savings REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'PAUSED_BEFORE_SUBMIT',
    created_at TEXT NOT NULL
);
"""


def _connect(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    return conn


def stage_switch_form(
    db: Path,
    *,
    run_id: str,
    message_id: str | None = None,
    vendor: str,
    current_plan: str,
    current_monthly: float,
    target_provider: str,
    target_plan: str,
    target_monthly: float,
    currency: str,
    annual_savings: float,
) -> dict:
    """Pre-fill a sandboxed switch form and hard-stop before Submit/Pay."""
    created = datetime.now(UTC).isoformat(timespec="seconds")
    with closing(_connect(db)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if "message_id" not in {row["name"] for row in conn.execute("PRAGMA table_info(staged_switches)")}:
            conn.execute("ALTER TABLE staged_switches ADD COLUMN message_id TEXT")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS switch_by_message ON staged_switches(message_id)")
        cur = conn.execute(
            """
            INSERT INTO staged_switches
                (run_id, vendor, current_plan, current_monthly, target_provider,
                 target_plan, target_monthly, currency, annual_savings, status, created_at, message_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PAUSED_BEFORE_SUBMIT', ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET run_id=excluded.run_id,
                target_provider=excluded.target_provider, target_plan=excluded.target_plan,
                target_monthly=excluded.target_monthly, annual_savings=excluded.annual_savings
            RETURNING id
            """,
            (
                run_id, vendor, current_plan, current_monthly, target_provider,
                target_plan, target_monthly, currency, annual_savings, created, message_id,
            ),
        )
        switch_id = cur.fetchone()["id"]
    return {
        "id": switch_id,
        "vendor": vendor,
        "target_provider": target_provider,
        "target_plan": target_plan,
        "annual_savings": annual_savings,
        "status": "PAUSED_BEFORE_SUBMIT",
        "portal_url": f"/mock-portal/{switch_id}?" + urlencode({"run_id": run_id}),
    }


def list_staged_switches(db: Path) -> list[dict]:
    if not db.exists():
        return []
    with closing(_connect(db)) as conn:
        rows = conn.execute("SELECT * FROM staged_switches ORDER BY id DESC LIMIT 10").fetchall()
        return [dict(row) for row in rows]


def mock_portal_routes(db: Path, uploads: Path | None = None) -> APIRouter:
    router = APIRouter()

    @router.get("/mock-portal", response_class=HTMLResponse)
    @router.get("/mock-portal/{switch_id}", response_class=HTMLResponse)
    async def portal_view(switch_id: int | None = None, run_id: str | None = None) -> HTMLResponse:
        selected = None
        for ledger in (db, uploads) if run_id else (db,):
            if ledger is None or not ledger.exists():
                continue
            with closing(_connect(ledger)) as conn:
                selected = conn.execute(
                    "SELECT * FROM staged_switches WHERE (? IS NULL OR id = ?) "
                    "AND (? IS NULL OR run_id = ?) ORDER BY id DESC LIMIT 1",
                    (switch_id, switch_id, run_id, run_id),
                ).fetchone()
            if selected:
                break
        if switch_id is not None and selected is None:
            raise HTTPException(404, "Switch form not found")
        if not selected:
            body = "<p>No switch forms staged yet. Run BillGuard on a high-cost bill to pre-fill a switch form.</p>"
        else:
            selected = {k: escape(v, quote=True) if isinstance(v, str) else v for k, v in dict(selected).items()}
            body = f"""
            <div class="banner">HARD STOP · MAX_AUTO_SPEND = 0 · AGENT PAUSED BEFORE PAYMENT/SUBMIT</div>
            <h2>Pre-Filled Plan Switch Form #{selected['id']}</h2>
            <form onsubmit="event.preventDefault(); alert('Sandbox portal: human confirmation received (no real payment made).');">
              <label>Current Provider &amp; Plan<input readonly value="{selected['vendor']} — {selected['current_plan']} ({selected['currency']} {selected['current_monthly']:.2f}/mo)"></label>
              <label>Selected Cheaper Plan<input readonly value="{selected['target_provider']} — {selected['target_plan']} ({selected['currency']} {selected['target_monthly']:.2f}/mo)"></label>
              <label>Estimated Annual Savings<input readonly value="{selected['currency']} {selected['annual_savings']:,.2f} / year"></label>
              <label>Agent Guardrail Status<input readonly value="{selected['status']} (Run {selected['run_id']})"></label>
              <button type="submit">Human Confirm &amp; Submit Switch (Sandbox Only)</button>
            </form>
            """
        html = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>BillGuard Sandboxed Switch Portal</title>
        <style>body{{font-family:Inter,system-ui,sans-serif;max-width:580px;margin:40px auto;padding:20px;background:#f1f5f9;color:#0f172a}}
        .card{{background:#fff;padding:24px;border-radius:18px;box-shadow:0 12px 32px rgba(15,23,42,.08)}}
        .banner{{background:#fff1ed;color:#c2410c;border:1px solid #fdba74;padding:10px 14px;border-radius:10px;font:700 11px monospace;margin-bottom:16px}}
        label{{display:grid;gap:5px;margin-bottom:12px;font-size:12px;font-weight:600;color:#475569}}
        input{{padding:10px 12px;border-radius:10px;border:1px solid #cbd5e1;background:#f8fafc;color:#0f172a;font-size:13px}}
        button{{width:100%;padding:12px;border-radius:99px;border:none;background:#0f172a;color:#fff;font-weight:700;cursor:pointer;margin-top:8px}}</style>
        </head><body><div class="card">{body}<p style="margin-top:16px;font-size:12px"><a href="/#overview">← Back to BillGuard Dashboard</a></p></div></body></html>"""
        return HTMLResponse(html)

    return router
