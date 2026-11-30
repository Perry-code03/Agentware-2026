"""Build and persist the dashboard report for each analyzed bill."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from pydantic import Field, ValidationError

from src.bill_history import price_hike_pct, stored_comparison, update_report_price
from src.reminder_schedule import CHEAPER_ALTERNATIVE_FOUND, CALENDAR_SKIPPED
from src.schemas import BillRecord, StrictRecord

REPORT_SCHEMA = """
CREATE TABLE IF NOT EXISTS bill_reports (
    message_id TEXT PRIMARY KEY REFERENCES processed_messages(message_id),
    run_id TEXT NOT NULL, payload TEXT NOT NULL
);
"""


class BillDetails(StrictRecord):
    vendor: str
    plan_name: str | None = None
    amount: float | None
    currency: str
    billing_cycle: str
    invoice_date: date | None = None
    renewal_date: date | None = None
    trial_end_date: date | None = None
    is_free_trial: bool = False


class Anomalies(StrictRecord):
    price_hike_pct: float | None = None
    previous_amount: float | None = None
    duplicate_flag: bool = False
    trial_days_left: int | None = None
    flags: list[str] = Field(default_factory=list)


class PlanOffer(StrictRecord):
    provider: str
    plan_name: str
    monthly_price: float
    annual_savings: float
    url: str
    source: str | None = None


class SecurityReport(StrictRecord):
    firewall_warnings: list[str] = Field(default_factory=list)
    math_warnings: list[str] = Field(default_factory=list)
    redacted_count: int = 0
    policy_blocks: list[str] = Field(default_factory=list)


class ActionsTaken(StrictRecord):
    gmail_draft_status: str = "NOT_CREATED"
    draft_subject: str | None = None
    draft_body: str | None = None
    reminder_filename: str | None = None
    reminder_date: date | None = None
    calendar_status: str | None = None
    alert_sent: bool = False
    google_event_id: str | None = None
    google_calendar_url: str | None = None
    gmail_draft_id: str | None = None


class BillReport(StrictRecord):
    bill: BillDetails
    anomalies: Anomalies
    cheaper_plans: list[PlanOffer] = Field(default_factory=list)
    security_report: SecurityReport = Field(default_factory=SecurityReport)
    actions_taken: ActionsTaken = Field(default_factory=ActionsTaken)
    trace_file: str | None = None
    status: Literal["COMPLETED", "BLOCKED", "FAILED"] = "COMPLETED"
    blocked_stage: str | None = None
    blocked_reason: str | None = None
    retryable: bool = False
    llm_used: bool = False
    llm_model: str = "None (Local Fallback)"
    llm_errors: list[str] = Field(default_factory=list)
    tokens_used: int = 0
    cost_usd: float = 0
    is_unknown_vendor: bool = False
    note: str | None = None


def build_report(
    bill: BillRecord | None, flags: list[str], previous: float | None, events: list[dict], trace: Path,
    **outcome,
) -> BillReport:
    warnings, math_warnings, blocks, offers, llm_errors = [], [], [], [], []
    actions = ActionsTaken()
    for event in events:
        if event["state"] == "FIREWALL_SCAN":
            warnings.extend(event.get("security_warnings", []))
        elif event["state"] == "QUARANTINED_INVOICE":
            outcome["note"] = event["detail"]
        elif event["state"] == "BILL_MATH_AUDIT":
            math_warnings.extend(event.get("security_warnings", []))
        verdict = event.get("policy_verdict")
        if verdict in {"BLOCK", "DRAFT_ONLY"}:
            blocks.append(event.get("rule_triggered") or verdict)
        if "comparison_plans" in event:
            offers = [PlanOffer.model_validate(plan) for plan in event["comparison_plans"]]
        if event.get("draft_body"):
            actions.draft_body = event["draft_body"]
            actions.draft_subject = event["draft_subject"]
            actions.gmail_draft_status = event["gmail_draft_status"]
        if event.get("reminder_path"):
            actions.reminder_filename = Path(event["reminder_path"]).name
        if event.get("reminder_date"):
            actions.reminder_date = date.fromisoformat(event["reminder_date"])
        if event["state"] in {"ics_calendar_skipped", "google_calendar_skipped"} and event.get("reason") == CHEAPER_ALTERNATIVE_FOUND:
            actions.calendar_status = CALENDAR_SKIPPED
        if event.get("alert_sent"):
            actions.alert_sent = True
        if event.get("google_event_id"):
            actions.google_event_id = event["google_event_id"]
            actions.google_calendar_url = event.get("google_calendar_url")
        if event.get("gmail_draft_id"):
            actions.gmail_draft_id = event["gmail_draft_id"]
        if event["state"] == "LLM_ERROR":
            llm_errors.append(event.get("detail", "Gemini request failed"))
    due = bill.trial_end_date if bill and bill.is_free_trial else None
    details = (BillDetails.model_validate(bill.model_dump(include=set(BillDetails.model_fields)))
               if bill else BillDetails(vendor="Unidentified bill", plan_name=None, amount=None,
                                         currency="", billing_cycle=""))
    return BillReport(
        bill=details,
        anomalies=Anomalies(
            price_hike_pct=price_hike_pct(bill.amount, previous) if bill else None,
            previous_amount=previous, duplicate_flag="DUPLICATE_CHARGE" in flags,
            trial_days_left=(due - datetime.now(UTC).date()).days if due else None, flags=flags,
        ),
        cheaper_plans=offers,
        security_report=SecurityReport(firewall_warnings=warnings, math_warnings=math_warnings, redacted_count=len(warnings),
                                       policy_blocks=list(dict.fromkeys(blocks))),
        actions_taken=actions, trace_file=str(trace), llm_errors=llm_errors, **outcome,
    )


def report_json(connection, message_id, report):
    """Resolve the price comparison under the same write lock as the report."""
    payload = report.model_dump(mode="json")
    if report.bill.amount is not None and (comparison := stored_comparison(connection, message_id)):
        hike = "PRICE_HIKE" in (comparison.flags or "").split(",")
        update_report_price(payload["anomalies"], comparison.amount, comparison.previous_amount, hike)
    return json.dumps(payload)


def save_report(db: Path, message_id: str, run_id: str, report: BillReport, *, complete: bool = False) -> None:
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "INSERT OR IGNORE INTO processed_messages VALUES (?,NULL,NULL,?)",
            (message_id, datetime.now(UTC).isoformat()),
        )
        connection.execute(
            "INSERT INTO bill_reports (message_id,run_id,payload) VALUES (?,?,?) "
            "ON CONFLICT(message_id) DO UPDATE SET run_id=excluded.run_id,payload=excluded.payload",
            (message_id, run_id, report_json(connection, message_id, report)),
        )
        if complete:
            connection.execute("DELETE FROM bill_followups WHERE message_id=?", (message_id,))


def mark_alert_sent(db: Path, run_id: str, message_id: str | None = None) -> None:
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "UPDATE bill_reports SET payload=json_set(payload, '$.actions_taken.alert_sent', json('true')) "
            "WHERE run_id=? AND json_valid(payload) AND (? IS NULL OR message_id=?)", (run_id, message_id, message_id),
        )


def recent_reports(*databases: Path) -> list[dict]:
    entries = []
    for db in databases:
        if db.is_file():
            entries.extend(_read_reports(db))
    unique = {}
    for created_at, message_id, report in sorted(entries, key=lambda entry: entry[0], reverse=True):
        unique.setdefault(message_id, _report_payload(message_id, created_at, report))
    return list(unique.values())[:30]


def _stored_report(payload: str) -> BillReport | None:
    """A newer writer can add fields while older readers still validate known data."""
    try:
        report = BillReport.model_validate_json(payload, extra="ignore")
    except ValidationError:
        return None
    security = report.security_report
    if report.blocked_stage == "BILL_MATH_AUDIT" and "math_warnings" not in security.model_fields_set:
        # Older writers counted reconciliation warnings as firewall redactions.
        prefixes = ("Declared total ", "Subtotal uses ", "Tax uses ", "Discount uses ", "Fee uses ")
        security.math_warnings = [w for w in security.firewall_warnings if w.startswith(prefixes)]
        security.firewall_warnings = [w for w in security.firewall_warnings if not w.startswith(prefixes)]
        security.redacted_count = len(security.firewall_warnings)
    return report


def _ledger_report(connection, row) -> BillReport:
    flags = row["anomaly_flag"].split(",") if row["anomaly_flag"] else []
    details = {key: row[key] for key in BillDetails.model_fields if key in row.keys()}
    details["is_free_trial"] = bool(details["is_free_trial"])
    for key in ("invoice_date", "renewal_date", "trial_end_date"):
        details[key] = date.fromisoformat(details[key]) if details.get(key) else None
    previous = (stored_comparison(connection, row["message_id"]).previous_amount
                if "bill_date" in row.keys() else None)
    anomalies = Anomalies(flags=flags, duplicate_flag="DUPLICATE_CHARGE" in flags,
                          previous_amount=previous, price_hike_pct=price_hike_pct(row["amount"], previous))
    report = BillReport(bill=BillDetails.model_validate(details), anomalies=anomalies)
    if row["payload"] is not None:
        report.status = "FAILED"
        report.blocked_stage = "REPORT_READ"
        report.blocked_reason = "The saved analysis could not be read. Bill details come from the ledger."
    return report


def _read_reports(db: Path) -> list[tuple]:
    with closing(sqlite3.connect(db)) as connection:
        connection.execute("BEGIN")
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "bills" not in tables:
            return []
        connection.row_factory = sqlite3.Row
        join = "LEFT JOIN bill_reports r ON r.message_id=b.message_id" if "bill_reports" in tables else ""
        payload = "r.payload" if join else "NULL AS payload"
        approval = ("(SELECT status FROM pending_approvals a WHERE a.message_id=b.message_id "
                    "AND action_type='gmail_draft') AS approval_status") if "pending_approvals" in tables else "NULL AS approval_status"
        rows = connection.execute(
            f"SELECT b.*, {payload}, {approval} FROM bills b {join} "
            "WHERE b.message_id NOT LIKE 'seed:%' ORDER BY b.created_at DESC, b.id DESC LIMIT 30"
        ).fetchall()
        standalone = connection.execute(
            "SELECT p.processed_at, r.message_id, r.payload FROM bill_reports r "
            "JOIN processed_messages p USING(message_id) LEFT JOIN bills b USING(message_id) "
            "WHERE b.message_id IS NULL ORDER BY p.processed_at DESC LIMIT 30"
        ).fetchall() if join else []
        reports = [(row["processed_at"], row["message_id"], report.model_dump(mode="json"))
                   for row in standalone if (report := _stored_report(row["payload"])) is not None]
        for row in rows:
            report = _stored_report(row["payload"]) if row["payload"] is not None else None
            if report is None:
                report = _ledger_report(connection, row)
            if row["approval_status"] and report.actions_taken.gmail_draft_status != "SAVED":
                report.actions_taken.gmail_draft_status = row["approval_status"]
            reports.append((row["created_at"], row["message_id"], report.model_dump(mode="json")))
    return reports


def _report_payload(message_id: str, created_at: str, report: dict) -> dict:
    filename = report["actions_taken"]["reminder_filename"]
    return {"id": message_id, "created_at": created_at, **report,
            "reminder_url": "/reminders/" + quote(filename, safe="") if filename else None}


def latest_run_report(run_id: str, *databases: Path) -> dict | None:
    newest = None
    for db in databases:
        if not db.is_file():
            continue
        with closing(sqlite3.connect(db)) as connection:
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='bill_reports'").fetchone():
                continue
            rows = connection.execute(
                "SELECT r.message_id, p.processed_at, r.payload FROM bill_reports r "
                "JOIN processed_messages p USING(message_id) WHERE r.run_id=? "
                "AND json_valid(r.payload) "
                "ORDER BY (json_extract(r.payload, '$.status') = 'FAILED') DESC, p.processed_at DESC",
                (run_id,),
            )
            for message_id, created_at, payload in rows:
                if (report := _stored_report(payload)) is None:
                    continue
                if newest is None or created_at > newest["created_at"]:
                    newest = _report_payload(message_id, created_at, report.model_dump(mode="json"))
                break
    return newest


def reports_for_run(db: Path, run_id: str) -> list[dict]:
    db = Path(db)
    if not db.is_file():
        return []
    with closing(sqlite3.connect(db)) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='bill_reports'").fetchone():
            return []
        rows = connection.execute(
            "SELECT r.message_id, r.payload, a.id, a.run_id, a.action_type FROM bill_reports r "
            "LEFT JOIN pending_approvals a ON a.id=(SELECT p.id FROM pending_approvals p "
            "WHERE p.message_id=r.message_id AND p.status='PENDING' "
            "ORDER BY (p.action_type='gmail_draft') DESC, (p.action_type='draft_review') DESC, p.id LIMIT 1) "
            "WHERE r.run_id=? ORDER BY r.rowid", (run_id,),
        ).fetchall()
    return [{**report.model_dump(mode="json"),
             "id": message_id, "run_id": run_id, "approval_id": approval_id,
             "approval_run_id": approval_run_id, "approval_type": approval_type}
            for message_id, payload, approval_id, approval_run_id, approval_type in rows
            if (report := _stored_report(payload)) is not None]
