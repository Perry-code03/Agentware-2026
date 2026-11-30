"""Financial history follows the dates on the invoices, including late imports."""

import json
import sqlite3
from datetime import UTC, date, datetime, timedelta

import pytest

from src.history_routes import _renewals
from src.audit import Trace
from src.bill_outcome import persist_interrupted_bill
from src.invoice_response import BILL_SCHEMA, decode_bill
from src.ledger import Ledger
from src.local_extraction import extract_local
from src.reports import build_report, latest_run_report, recent_reports, save_report
from src.schemas import RawEmail


IMPORT = datetime(2026, 11, 30, 10, tzinfo=UTC)


def invoice(amount, labels=""):
    return extract_local(f"Vendor: Sample Fiber\nTotal Due: INR {amount}\n{labels}")


def record(ledger, name, bill, *, when=IMPORT, **kwargs):
    email = RawEmail(message_id=name, sender="", subject="", body="")
    return ledger.record_bill(email, bill, recorded_at=when, **kwargs)


def test_backfilled_invoice_corrects_successor_report_and_pending_followup(tmp_path):
    ledger = Ledger(tmp_path / "ledger.db")
    nov = invoice(1200, "Invoice Date: 2026-11-01\nDue Date: 2026-11-15")
    oct_bill = invoice(1000, "Billing Date: 2026-10-01\nDue Date: 2026-12-01")
    assert record(ledger, "nov", nov, defer_completion=True) == []
    original_report = build_report(nov, ["MONTHLY_BUDGET_EXCEEDED"], None, [], tmp_path / "trace")
    save_report(ledger.path, "nov", "run-nov", original_report)
    assert record(ledger, "oct", oct_bill, when=IMPORT + timedelta(hours=1)) == []
    assert ledger.previous_bill_amount(nov, "nov") == 1000
    assert ledger.previous_bill_amount(oct_bill, "oct") is None
    assert ledger.burn_rate() == {"INR": {"monthly": 1200, "annual": 14400}}
    assert ledger.jobs.pending("nov")[1] == ["PRICE_HIKE"]
    nov_card = next(report for report in recent_reports(ledger.path) if report["id"] == "nov")
    for report in (latest_run_report("run-nov", ledger.path), nov_card):
        assert report["anomalies"]["previous_amount"] == 1000
        assert report["anomalies"]["price_hike_pct"] == 20
        assert set(report["anomalies"]["flags"]) == {"PRICE_HIKE", "MONTHLY_BUDGET_EXCEEDED"}

    # A worker finishing later can still have the original in-memory report.
    save_report(ledger.path, "nov", "run-nov", original_report)
    assert "PRICE_HIKE" in latest_run_report("run-nov", ledger.path)["anomalies"]["flags"]

    mid = invoice(1150, "Invoice Date: 2026-10-20")
    assert record(ledger, "mid", mid) == ["PRICE_HIKE"]
    assert ledger.jobs.pending("nov")[1] == []
    reviewed = latest_run_report("run-nov", ledger.path)["anomalies"]
    assert (reviewed["previous_amount"], reviewed["price_hike_pct"], reviewed["flags"]) == (
        1150, 4.35, ["MONTHLY_BUDGET_EXCEEDED"])
    ledger.preferences.record_savings("nov", 300)
    ledger.preferences.record_savings("oct", 100)
    assert ledger.preferences.savings() == {"INR": 300}


def test_due_then_import_date_fallback_and_equal_date_tiebreak(tmp_path):
    ledger = Ledger(tmp_path / "ledger.db")
    latest = invoice(1200, "Due Date: 2026-11-30")
    earlier = invoice(1000, "Due Date: 2026-10-30")
    assert record(ledger, "latest", latest) == []
    assert record(ledger, "earlier", earlier, when=IMPORT + timedelta(days=1)) == []
    assert ledger.detect_anomalies(invoice(1100, "Due Date: 2026-10-15"), today=IMPORT.date()) == []
    assert ledger.burn_rate()["INR"]["monthly"] == 1200
    assert ledger.previous_bill_amount(latest, "latest") == 1000
    same_day = invoice(1250)
    assert record(ledger, "same-day", same_day) == []
    assert ledger.previous_bill_amount(same_day, "same-day") == 1200
    assert ledger.burn_rate()["INR"]["monthly"] == 1250


def test_duplicate_window_uses_charge_dates_even_when_imported_together(tmp_path):
    ledger = Ledger(tmp_path / "ledger.db")
    assert record(ledger, "nov", invoice(1000, "Invoice Date: 2026-11-01"), block_duplicates=True) == []
    assert record(ledger, "oct", invoice(1000, "Invoice Date: 2026-10-01"), block_duplicates=True) == []
    assert record(ledger, "copy", invoice(1000, "Invoice Date: 2026-10-25"),
                  when=IMPORT + timedelta(days=20), block_duplicates=True) == ["DUPLICATE_CHARGE"]


def test_interrupted_report_retains_chronological_price_comparison(tmp_path):
    ledger = Ledger(tmp_path / "ledger.db")
    record(ledger, "nov", invoice(1200, "Invoice Date: 2026-11-01"), defer_completion=True)
    record(ledger, "oct", invoice(1000, "Invoice Date: 2026-10-01"))
    trace = Trace(tmp_path / "traces", "nov")
    trace.append("DEDUPLICATE", bill_message_id="nov")
    persist_interrupted_bill(ledger.path, trace, "TOOL_PLAN")
    report = latest_run_report("nov", ledger.path)
    assert report["status"] == "BLOCKED"
    assert report["anomalies"]["flags"] == ["PRICE_HIKE"]
    assert (report["anomalies"]["previous_amount"], report["anomalies"]["price_hike_pct"]) == (1000, 20)


def test_legacy_ledger_reconciles_existing_rows_using_due_dates(tmp_path):
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as connection:
        connection.executescript("""
            CREATE TABLE processed_messages(message_id TEXT PRIMARY KEY, sender TEXT, subject TEXT, processed_at TEXT);
            CREATE TABLE bills(id INTEGER PRIMARY KEY, message_id TEXT UNIQUE, vendor TEXT, plan_name TEXT,
                amount REAL, currency TEXT, billing_cycle TEXT, renewal_date TEXT, is_free_trial INTEGER,
                trial_end_date TEXT, support_email TEXT, anomaly_flag TEXT, created_at TEXT);
            INSERT INTO processed_messages VALUES ('nov','','','2026-11-28'), ('oct','','','2026-11-29');
            INSERT INTO bills VALUES (1,'nov','Sample Fiber',NULL,1200,'INR','monthly','2026-11-12',0,
                NULL,NULL,'FREE_TRIAL_EXPIRING','2026-11-28T00:00:00+00:00');
            INSERT INTO bills VALUES (2,'oct','Sample Fiber',NULL,1000,'INR','monthly','2026-10-12',0,
                NULL,NULL,NULL,'2026-11-29T00:00:00+00:00');
        """)
    ledger = Ledger(db)
    assert ledger.burn_rate()["INR"]["monthly"] == 1200
    nov = next(report for report in recent_reports(db) if report["id"] == "nov")
    assert set(nov["anomalies"]["flags"]) == {"PRICE_HIKE", "FREE_TRIAL_EXPIRING"}
    assert (nov["anomalies"]["previous_amount"], nov["anomalies"]["price_hike_pct"]) == (1000, 20)
    assert record(ledger, "dec", invoice(1440, "Billing Date: 2026-12-01")) == ["PRICE_HIKE"]


@pytest.mark.parametrize("label", ["Invoice Date", "Billing Date", "Bill Date", "Issue Date"])
def test_local_invoice_date_is_distinct_from_payment_due(label):
    bill = invoice(90, f"{label}: 2026-10-02\nDue Date: 2026-11-15")
    assert bill.model_dump().get("invoice_date") == date(2026, 10, 2)
    assert bill.renewal_date == date(2026, 11, 15)


def test_gemini_accepts_invoice_date_in_structured_response():
    assert "invoice_date" in BILL_SCHEMA["properties"]
    data = {"is_bill": True, "vendor": "Sample Fiber", "amount": 1200, "currency": "INR",
            "invoice_date": "2026-11-01", "renewal_date": "2026-11-15"}
    assert decode_bill(json.dumps(data)).invoice_date == date(2026, 11, 1)


def test_upcoming_renewal_uses_latest_invoice_across_sources(tmp_path):
    live, uploads = (Ledger(tmp_path / name) for name in ("live.db", "uploads.db"))
    today = datetime.now(UTC).date()
    newer = invoice(1200, f"Invoice Date: {today}\nDue Date: {today + timedelta(days=10)}")
    older = invoice(1000, f"Invoice Date: {today - timedelta(days=30)}\nDue Date: {today + timedelta(days=20)}")
    record(live, "newer", newer)
    record(uploads, "older", older, when=IMPORT + timedelta(hours=1))
    result, = _renewals(live.path, uploads.path)
    assert (result["amount"], result["days_left"]) == (1200, 10)
