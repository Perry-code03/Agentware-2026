"""SQLite storage for budget settings, review items, and savings projections."""

import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import Field

from src.audit import Trace, last_event
from src.policy import PolicyEngine, PolicyViolation
from src.schemas import StrictRecord


class BudgetRules(StrictRecord):
    monthly_budget_cap: float = Field(default=3000.0, ge=0, le=1e9)
    hike_alert_pct: float = Field(default=10.0, ge=0, le=1000)
    trial_alert_days: int = Field(default=5, ge=0, le=365)
    min_annual_savings: float = Field(default=1000.0, ge=0, le=1e9)


SCHEMA = """
CREATE TABLE IF NOT EXISTS user_rules (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    monthly_budget_cap REAL NOT NULL DEFAULT 3000.0,
    hike_alert_pct REAL NOT NULL DEFAULT 10.0,
    trial_alert_days INTEGER NOT NULL DEFAULT 5,
    min_annual_savings REAL NOT NULL DEFAULT 1000.0
);
INSERT OR IGNORE INTO user_rules (id) VALUES (1);
CREATE TABLE IF NOT EXISTS pending_approvals (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, message_id TEXT NOT NULL,
    vendor TEXT NOT NULL, action_type TEXT NOT NULL, summary TEXT NOT NULL,
    recipient TEXT NOT NULL, draft_body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED')),
    created_at TEXT NOT NULL, decided_at TEXT, export_path TEXT,
    UNIQUE (message_id, action_type)
);
CREATE TABLE IF NOT EXISTS bill_savings (
    message_id TEXT PRIMARY KEY REFERENCES processed_messages(message_id),
    annual_savings REAL NOT NULL CHECK (annual_savings >= 0)
);
"""


def read_rules(connection: sqlite3.Connection) -> BudgetRules:
    row = connection.execute(
        "SELECT monthly_budget_cap, hike_alert_pct, trial_alert_days, min_annual_savings "
        "FROM user_rules WHERE id = 1"
    ).fetchone()
    return BudgetRules(
        monthly_budget_cap=row[0], hike_alert_pct=row[1],
        trial_alert_days=row[2], min_annual_savings=row[3],
    )


class Preferences:
    def __init__(self, connect: Callable[[], sqlite3.Connection]) -> None:
        self.connect = connect

    def rules(self) -> BudgetRules:
        with closing(self.connect()) as connection:
            return read_rules(connection)

    def save_rules(self, rules: BudgetRules) -> BudgetRules:
        PolicyEngine().check_action("save_budget_rules")
        with closing(self.connect()) as connection, connection:
            connection.execute(
                "UPDATE user_rules SET monthly_budget_cap=:monthly_budget_cap, hike_alert_pct=:hike_alert_pct, "
                "trial_alert_days=:trial_alert_days, min_annual_savings=:min_annual_savings WHERE id=1",
                rules.model_dump(),
            )
        return rules

    def hold(
        self, run_id: str, message_id: str, vendor: str, action_type: str, summary: str,
        *, recipient: str = "", draft_body: str = "",
    ) -> None:
        PolicyEngine().check_action("queue_human_approval")
        with closing(self.connect()) as connection, connection:
            connection.execute(
                """
                INSERT INTO pending_approvals
                    (run_id, message_id, vendor, action_type, summary, recipient, draft_body, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(message_id, action_type) DO NOTHING
                """,
                (run_id, message_id, vendor, action_type, summary, recipient, draft_body, _now()),
            )

    def pending(self) -> list[dict]:
        with closing(self.connect()) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                """
                SELECT id, vendor, action_type, summary, recipient, draft_body, status
                FROM pending_approvals WHERE status='PENDING' ORDER BY id LIMIT 100
                """
            )
            return [dict(row) for row in rows]

    def resolve(self, identifier: int, approve: bool, drafts: Path, traces: Path) -> dict:
        decision = PolicyEngine().check_action("resolve_human_approval")
        with closing(self.connect()) as connection, connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN IMMEDIATE")
            item = connection.execute("SELECT * FROM pending_approvals WHERE id=?", (identifier,)).fetchone()
            if item is None:
                raise LookupError("Approval item not found")
            if item["status"] != "PENDING":
                raise ValueError("Approval item has already been resolved")
            status = "APPROVED" if approve else "REJECTED"
            export = _export_draft(item, drafts) if approve and item["recipient"] else None
            connection.execute(
                "UPDATE pending_approvals SET status=?, decided_at=?, export_path=? WHERE id=?",
                (status, _now(), str(export) if export else None, identifier),
            )
            trace = Trace(traces, item["run_id"])
            latest = last_event(trace.path)
            trace.append(
                f"HUMAN_{status}", f"{item['action_type']} for {item['vendor']}",
                policy_verdict=decision.verdict, approval_id=identifier,
                tokens_used=latest.get("tokens_used", 0), cost_usd=latest.get("cost_usd", 0),
            )
        return {"id": identifier, "status": status, "draft": export.name if export else None}

    def record_savings(self, message_id: str, annual: float) -> None:
        with closing(self.connect()) as connection, connection:
            connection.execute(
                "INSERT INTO bill_savings (message_id, annual_savings) VALUES (?, ?) "
                "ON CONFLICT(message_id) DO UPDATE SET annual_savings=excluded.annual_savings",
                (message_id, annual),
            )

    def savings(self) -> dict[str, float]:
        with closing(self.connect()) as connection:
            rows = connection.execute(
                """
                WITH latest AS (
                    SELECT b.currency, s.annual_savings,
                        ROW_NUMBER() OVER (PARTITION BY lower(b.vendor), lower(coalesce(b.plan_name,'')), b.currency
                                           ORDER BY b.created_at DESC, b.id DESC) AS rank
                    FROM bills b LEFT JOIN bill_savings s USING (message_id)
                    WHERE b.message_id NOT LIKE 'seed:%'
                )
                SELECT currency, SUM(annual_savings) FROM latest
                WHERE rank=1 AND annual_savings>0 GROUP BY currency ORDER BY currency
                """
            )
            return {currency: float(round(Decimal(str(total)), 2)) for currency, total in rows}


def _export_draft(item: sqlite3.Row, directory: Path) -> Path:
    PolicyEngine().check_action("export_approval_draft")
    if item["action_type"] != "gmail_draft":
        raise PolicyViolation("INVALID_DRAFT_APPROVAL")
    message = EmailMessage(policy=SMTP)
    message["To"] = item["recipient"]
    sender = os.getenv("IMAP_USER", "").strip()
    if "@" in sender and not any(char.isspace() for char in sender):
        message["From"] = sender
    message["Date"] = datetime.now(UTC)
    message["X-Unsent"] = "1"
    message["Subject"] = "Request to review my subscription"
    message.set_content(item["draft_body"])
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"billguard-approval-{item['id']}.eml"
    with NamedTemporaryFile(dir=directory, delete=False) as temporary:
        temporary.write(message.as_bytes())
    path = Path(temporary.name)
    try:
        path.replace(target)
    finally:
        path.unlink(missing_ok=True)
    return target


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
