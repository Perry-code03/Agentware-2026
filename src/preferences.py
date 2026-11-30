"""SQLite storage for budget settings, cryptographically bound approvals, and savings."""

import imaplib
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator

from src.actions import save_gmail_draft
from src.vendor_store import VendorStore
from src.audit import Trace, last_event
from src.draft_export import export_draft
from src.firewall import scrub_outbound_text
from src.plan_comparison import clean_city
from src.policy import PolicyEngine, PolicyViolation
from src.schemas import StrictRecord


class BudgetRules(StrictRecord):
    monthly_budget_cap: float = Field(default=3000.0, ge=0, le=1e9)
    hike_alert_pct: float = Field(default=10.0, ge=0, le=1000)
    trial_alert_days: int = Field(default=5, ge=0, le=365)
    min_annual_savings: float = Field(default=1000.0, ge=0, le=1e9)
    auto_popup_enabled: bool = True
    currency: Literal["INR", "USD", "EUR", "GBP"] = "INR"
    user_city: str = Field(default="", max_length=60)

    @field_validator("user_city")
    @classmethod
    def validate_user_city(cls, value: str) -> str:
        city = clean_city(value)
        if value.strip() and not city:
            raise ValueError("Enter a city name only")
        return city


SCHEMA = """
CREATE TABLE IF NOT EXISTS user_rules (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    monthly_budget_cap REAL NOT NULL DEFAULT 3000.0,
    hike_alert_pct REAL NOT NULL DEFAULT 10.0,
    trial_alert_days INTEGER NOT NULL DEFAULT 5,
    min_annual_savings REAL NOT NULL DEFAULT 1000.0,
    auto_popup_enabled INTEGER NOT NULL DEFAULT 1,
    currency TEXT NOT NULL DEFAULT 'INR',
    user_city TEXT NOT NULL DEFAULT ''
);
INSERT OR IGNORE INTO user_rules (id) VALUES (1);
CREATE TABLE IF NOT EXISTS pending_approvals (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, message_id TEXT NOT NULL,
    vendor TEXT NOT NULL, action_type TEXT NOT NULL, summary TEXT NOT NULL,
    recipient TEXT NOT NULL, draft_body TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED')),
    created_at TEXT NOT NULL, decided_at TEXT, export_path TEXT,
    UNIQUE (message_id, action_type)
);
CREATE TABLE IF NOT EXISTS bill_savings (
    message_id TEXT PRIMARY KEY REFERENCES processed_messages(message_id),
    annual_savings REAL NOT NULL CHECK (annual_savings >= 0)
);
"""


def _payload_hash(vendor: str, action_type: str, recipient: str, draft_body: str) -> str:
    canonical = f"{vendor.strip().casefold()}|{action_type}|{recipient.strip()}|{draft_body}"
    return sha256(canonical.encode("utf-8")).hexdigest()


def _ensure_payload_hash_column(connection: sqlite3.Connection) -> None:
    cols = {row[1] for row in connection.execute("PRAGMA table_info(pending_approvals)")}
    if cols and "payload_sha256" not in cols:
        connection.execute("ALTER TABLE pending_approvals ADD COLUMN payload_sha256 TEXT NOT NULL DEFAULT ''")


def read_rules(connection: sqlite3.Connection) -> BudgetRules:
    row = connection.execute(
        "SELECT monthly_budget_cap, hike_alert_pct, trial_alert_days, min_annual_savings, auto_popup_enabled, currency, user_city "
        "FROM user_rules WHERE id = 1"
    ).fetchone()
    return BudgetRules(
        monthly_budget_cap=row[0], hike_alert_pct=row[1],
        trial_alert_days=row[2], min_annual_savings=row[3], auto_popup_enabled=bool(row[4]), currency=row[5], user_city=row[6],
    )


class Preferences:
    def __init__(self, connect: Callable[[], sqlite3.Connection]) -> None:
        self.connect = connect
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            _ensure_payload_hash_column(connection)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(user_rules)")}
            if "auto_popup_enabled" not in columns:
                connection.execute("ALTER TABLE user_rules ADD COLUMN auto_popup_enabled INTEGER NOT NULL DEFAULT 1")
            if "currency" not in columns:
                connection.execute("ALTER TABLE user_rules ADD COLUMN currency TEXT NOT NULL DEFAULT 'INR'")
            if "user_city" not in columns:
                connection.execute("ALTER TABLE user_rules ADD COLUMN user_city TEXT NOT NULL DEFAULT ''")

    def rules(self) -> BudgetRules:
        with closing(self.connect()) as connection:
            return read_rules(connection)

    def save_rules(self, rules: BudgetRules) -> BudgetRules:
        PolicyEngine().check_action("save_budget_rules")
        provided = rules.model_dump(exclude_unset=True)
        with closing(self.connect()) as connection, connection:
            connection.execute(
                "UPDATE user_rules SET monthly_budget_cap=:monthly_budget_cap, hike_alert_pct=:hike_alert_pct, "
                "trial_alert_days=:trial_alert_days, min_annual_savings=:min_annual_savings, "
                "auto_popup_enabled=COALESCE(:auto_popup_enabled, auto_popup_enabled), "
                "currency=COALESCE(:currency, currency), user_city=COALESCE(:user_city, user_city) WHERE id=1",
                {**rules.model_dump(), "auto_popup_enabled": provided.get("auto_popup_enabled"),
                 "currency": provided.get("currency"), "user_city": provided.get("user_city")},
            )
            return read_rules(connection)

    def hold(
        self, run_id: str, message_id: str, vendor: str, action_type: str, summary: str,
        *, recipient: str = "", draft_body: str = "",
    ) -> None:
        PolicyEngine().check_action("queue_human_approval")
        safe_body, _ = scrub_outbound_text(draft_body)
        digest = _payload_hash(vendor, action_type, recipient, safe_body)
        with closing(self.connect()) as connection, connection:
            connection.execute(
                """
                INSERT INTO pending_approvals
                    (run_id, message_id, vendor, action_type, summary, recipient, draft_body, payload_sha256, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(message_id, action_type) DO NOTHING
                """,
                (run_id, message_id, vendor, action_type, summary, recipient, safe_body, digest, _now()),
            )

    def pending(self) -> list[dict]:
        with closing(self.connect()) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                """
                SELECT id, vendor, action_type, summary, recipient, draft_body, payload_sha256, status
                FROM pending_approvals WHERE status='PENDING' ORDER BY id LIMIT 100
                """
            )
            return [dict(row) for row in rows]

    def resolve(self, identifier: int, approve: bool, drafts: Path, traces: Path,
                *, kill_flag: Path = Path("kill.flag"), expected_run_id: str | None = None) -> dict:
        decision = PolicyEngine().check_action("resolve_human_approval")
        with closing(self.connect()) as connection, connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN IMMEDIATE")
            item = connection.execute("SELECT * FROM pending_approvals WHERE id=?", (identifier,)).fetchone()
            if item is None or (expected_run_id is not None and item["run_id"] != expected_run_id):
                raise LookupError("Approval item not found")
            if item["status"] != "PENDING":
                raise ValueError("Approval item has already been resolved")

            stored_hash = item["payload_sha256"] if "payload_sha256" in item.keys() else ""
            if approve and stored_hash:
                expected_hash = _payload_hash(item["vendor"], item["action_type"], item["recipient"], item["draft_body"])
                if stored_hash != expected_hash:
                    raise PolicyViolation("APPROVAL_PAYLOAD_TAMPERED")

            status = "APPROVED" if approve else "REJECTED"
            db_path = connection.execute("PRAGMA database_list").fetchone()[2]
            namespace = sha256(db_path.encode("utf-8")).hexdigest()[:12]
            export = export_draft(item, drafts, namespace) if approve and item["recipient"] else None
            connection.execute(
                "UPDATE pending_approvals SET status=?, decided_at=?, export_path=? WHERE id=?",
                (status, _now(), str(export) if export else None, identifier),
            )
            trace = Trace(traces, item["run_id"])
            latest = last_event(trace.path)
            trace.append(
                f"HUMAN_{status}", f"{item['action_type']} for {item['vendor']}",
                policy_verdict=decision.verdict, approval_id=identifier,
                payload_sha256=stored_hash or None,
                tokens_used=latest.get("tokens_used", 0), cost_usd=latest.get("cost_usd", 0),
            )
        draft_mailbox, google_id = None, None
        if export:
            from src.watcher import mail_mode

            if mail_mode() == "real":
                from src.google_sync import create_gmail_draft

                def emit(state, detail, **fields):
                    trace.append(state, detail, tokens_used=latest.get("tokens_used", 0),
                                 cost_usd=latest.get("cost_usd", 0), **fields)

                google_id = create_gmail_draft({"id": identifier}, trace.run_id, db=db_path,
                                               kill_flag=kill_flag, emit=emit)
            else:
                draft_mailbox = _append_approved_draft(item, trace, latest, VendorStore(self.connect))
            if google_id or draft_mailbox == "gmail":
                with closing(self.connect()) as connection, connection:
                    connection.execute(
                        "UPDATE bill_reports SET payload=json_set(payload, '$.actions_taken.gmail_draft_status', "
                        "'SAVED', '$.actions_taken.gmail_draft_id', ?) WHERE message_id=?",
                        (google_id, item["message_id"]),
                    )
        return {
            "id": identifier,
            "status": status,
            "draft": export.name if export else None,
            "gmail_draft_appended": draft_mailbox == "gmail" or bool(google_id),
            "mock_draft_saved": draft_mailbox == "mock",
        }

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
                                           ORDER BY b.bill_date DESC, b.created_at DESC, b.id DESC) AS rank
                    FROM bills b LEFT JOIN bill_savings s USING (message_id)
                    WHERE b.message_id NOT LIKE 'seed:%'
                )
                SELECT currency, SUM(annual_savings) FROM latest
                WHERE rank=1 AND annual_savings>0 GROUP BY currency ORDER BY currency
                """
            )
            return {currency: float(round(Decimal(str(total)), 2)) for currency, total in rows}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")

def _append_approved_draft(item, trace, latest, vendors: VendorStore) -> str | None:
    from src.watcher import imap_configured, mail_mode

    mode = mail_mode()
    if mode == "gmail" and not imap_configured():
        return None
    if mode == "mock" and vendors.vendor_support_email(item["vendor"]) != item["recipient"]:
        return None
    trace.append("GMAIL_DRAFT_ATTEMPT", "Gmail draft requested from the provider",
                 tokens_used=latest.get("tokens_used", 0), cost_usd=latest.get("cost_usd", 0))
    try:
        appended = save_gmail_draft(item["recipient"], "Request to review my subscription",
                                    item["draft_body"], vendor=item["vendor"], vendors=vendors)
    except (PolicyViolation, OSError, imaplib.IMAP4.error, RuntimeError, ValueError):
        trace.append("GMAIL_DRAFT_FAILED", "Local draft is available for manual follow-up",
                     tokens_used=latest.get("tokens_used", 0), cost_usd=latest.get("cost_usd", 0))
        return None
    if appended:
        trace.append("GMAIL_DRAFT_SAVED", f"Draft stored in {mode} mailbox",
                     tokens_used=latest.get("tokens_used", 0), cost_usd=latest.get("cost_usd", 0))
    return mode if appended else None
