"""Build and persist the dashboard report for each analyzed bill."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from pydantic import Field

from src.schemas import BillRecord, StrictRecord

REPORT_SCHEMA = """
CREATE TABLE IF NOT EXISTS bill_reports (
    message_id TEXT PRIMARY KEY REFERENCES processed_messages(message_id),
    run_id TEXT NOT NULL, payload TEXT NOT NULL
);
"""


class BillDetails(StrictRecord):
    vendor: str
    plan_name: str | None
    amount: float | None
    currency: str
    billing_cycle: str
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
    source: str | None


class SecurityReport(StrictRecord):
    firewall_warnings: list[str] = Field(default_factory=list)
    redacted_count: int = 0
    policy_blocks: list[str] = Field(default_factory=list)


class ActionsTaken(StrictRecord):
    gmail_draft_status: str = "NOT_CREATED"
    draft_subject: str | None = None
    draft_body: str | None = None
    reminder_filename: str | None = None
    alert_sent: bool = False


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
    llm_used: bool = False
    llm_model: str = "None (Local Fallback)"
    tokens_used: int = 0
    cost_usd: float = 0
    is_unknown_vendor: bool = False
    note: str | None = None


def build_report(
    bill: BillRecord | None, flags: list[str], previous: float | None, events: list[dict], trace: Path,
    **outcome,
) -> BillReport:
    warnings, blocks, offers = [], [], []
    actions = ActionsTaken()
    for event in events:
        if event["state"] in {"FIREWALL_SCAN", "BILL_MATH_AUDIT"}:
            warnings.extend(event.get("security_warnings", []))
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
        if event.get("alert_sent"):
            actions.alert_sent = True
    due = bill.trial_end_date if bill and bill.is_free_trial else None
    details = (BillDetails.model_validate(bill.model_dump(include=set(BillDetails.model_fields)))
               if bill else BillDetails(vendor="Unidentified bill", plan_name=None, amount=None,
                                         currency="", billing_cycle=""))
    return BillReport(
        bill=details,
        anomalies=Anomalies(
            price_hike_pct=round((bill.amount - previous) / previous * 100, 2)
            if bill and previous and bill.amount > previous else None,
            previous_amount=previous, duplicate_flag="DUPLICATE_CHARGE" in flags,
            trial_days_left=(due - datetime.now(UTC).date()).days if due else None, flags=flags,
        ),
        cheaper_plans=offers,
        security_report=SecurityReport(firewall_warnings=warnings, redacted_count=len(warnings),
                                       policy_blocks=list(dict.fromkeys(blocks))),
        actions_taken=actions, trace_file=str(trace), **outcome,
    )


def save_report(db: Path, message_id: str, run_id: str, report: BillReport, *, complete: bool = False) -> None:
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "INSERT INTO bill_reports (message_id,run_id,payload) VALUES (?,?,?) "
            "ON CONFLICT(message_id) DO UPDATE SET run_id=excluded.run_id,payload=excluded.payload",
            (message_id, run_id, report.model_dump_json()),
        )
        if complete:
            connection.execute("DELETE FROM bill_followups WHERE message_id=?", (message_id,))


def mark_alert_sent(db: Path, run_id: str) -> None:
    with closing(sqlite3.connect(db)) as connection, connection:
        for message_id, payload in connection.execute(
            "SELECT message_id,payload FROM bill_reports WHERE run_id=?", (run_id,),
        ).fetchall():
            report = BillReport.model_validate_json(payload)
            report.actions_taken.alert_sent = True
            connection.execute("UPDATE bill_reports SET payload=? WHERE message_id=?",
                               (report.model_dump_json(), message_id))


def recent_reports(*databases: Path) -> list[dict]:
    entries = []
    for db in databases:
        if db.is_file():
            entries.extend(_read_reports(db))
    unique = {}
    for created_at, message_id, report in sorted(entries, key=lambda entry: entry[0], reverse=True):
        unique.setdefault(message_id, _report_payload(message_id, created_at, report))
    return list(unique.values())[:30]


def _read_reports(db: Path) -> list[tuple]:
    with closing(sqlite3.connect(db)) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "bills" not in tables:
            return []
        connection.row_factory = sqlite3.Row
        join = "LEFT JOIN bill_reports r ON r.message_id=b.message_id" if "bill_reports" in tables else ""
        payload = "r.payload" if join else "NULL AS payload"
        approval = ("(SELECT status FROM pending_approvals a WHERE a.message_id=b.message_id "
                    "AND action_type IN ('gmail_draft','mock_gmail_draft')) AS approval_status") if "pending_approvals" in tables else "NULL AS approval_status"
        rows = connection.execute(
            f"SELECT b.*, {payload}, {approval} FROM bills b {join} "
            "WHERE b.message_id NOT LIKE 'seed:%' ORDER BY b.created_at DESC, b.id DESC LIMIT 30"
        ).fetchall()
        standalone = connection.execute(
            "SELECT p.processed_at, r.message_id, r.payload FROM bill_reports r "
            "JOIN processed_messages p USING(message_id) LEFT JOIN bills b USING(message_id) "
            "WHERE b.message_id IS NULL ORDER BY p.processed_at DESC LIMIT 30"
        ).fetchall() if join else []
    reports = [(row["processed_at"], row["message_id"],
                BillReport.model_validate_json(row["payload"]).model_dump(mode="json")) for row in standalone]
    for row in rows:
        if row["payload"]:
            report = BillReport.model_validate_json(row["payload"])
        else:
            flags = (row["anomaly_flag"] or "").split(",") if row["anomaly_flag"] else []
            details = {key: row[key] for key in BillDetails.model_fields}
            details["is_free_trial"] = bool(details["is_free_trial"])
            for key in ("renewal_date", "trial_end_date"):
                details[key] = date.fromisoformat(details[key]) if details[key] else None
            report = BillReport(bill=BillDetails.model_validate(details),
                                anomalies=Anomalies(flags=flags, duplicate_flag="DUPLICATE_CHARGE" in flags))
        if row["approval_status"]:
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
            row = connection.execute(
                "SELECT r.message_id, p.processed_at, r.payload FROM bill_reports r "
                "JOIN processed_messages p USING(message_id) WHERE r.run_id=? "
                "ORDER BY p.processed_at DESC LIMIT 1",
                (run_id,),
            ).fetchone()
        if row and (newest is None or row[1] > newest[1]):
            newest = row
    if newest:
        message_id, created_at, payload = newest
        report = BillReport.model_validate_json(payload).model_dump(mode="json")
        return _report_payload(message_id, created_at, report)
    return None
