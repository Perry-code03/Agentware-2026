"""Check the overview's posted bill count and its most recent ledger entries."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.control import control_routes
from src.ledger import Ledger
from src.reports import build_report, save_report
from src.schemas import BillRecord, RawEmail
from src.supervisor import RunSupervisor


@pytest.fixture
def overview(tmp_path, monkeypatch):
    monkeypatch.setenv("BILLGUARD_VENDOR_CONTACTS", "{}")
    runner = RunSupervisor(db=tmp_path / "live.db", kill_flag=tmp_path / "kill.flag")
    app = FastAPI()
    app.include_router(control_routes(runner, lambda _: None, tmp_path / "drafts"))
    with TestClient(app) as client:
        yield client, runner


def record(ledger, identifier, day=0, *, vendor="Utility", amount=100):
    email = RawEmail(message_id=identifier, sender="", subject="", body="")
    bill = BillRecord(vendor=vendor, amount=amount, currency="USD", plan_name="Home")
    ledger.record_bill(email, bill, recorded_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=day))


def test_overview_empty_before_and_after_report_only_activity(overview, tmp_path):
    client, runner = overview
    result = client.get("/controls").json()
    assert result["bill_count"] == 0 and result["recent_bills"] == []
    assert not runner.db.exists() and not runner.upload_db.exists()

    ledger = Ledger(runner.upload_db)
    record(ledger, "seed:demo")
    report = build_report(None, [], None, [], tmp_path / "trace", status="BLOCKED")
    save_report(ledger.path, "report-only", "blocked-run", report)
    result = client.get("/controls").json()
    assert result["bill_count"] == 0 and result["recent_bills"] == []


def test_overview_counts_all_distinct_bills_and_returns_latest_matching_rows(overview):
    client, runner = overview
    live, uploads = Ledger(runner.db), Ledger(runner.upload_db)
    for index in range(34):
        record(live, f"live-{index}", index, amount=200 if index == 33 else 100 + index)
    record(uploads, "live-0", vendor="Old upload")
    record(uploads, "live-32", 38, vendor="Later upload", amount=55)
    record(uploads, "live-33", 33, vendor="Same-time upload")
    record(uploads, "upload-only", 40, vendor="Uploaded Utility", amount=75)
    record(live, "seed:example", 45)

    result = client.get("/controls").json()
    rows = result["recent_bills"]
    assert result["bill_count"] == 35
    assert len(rows) == len({row["message_id"] for row in rows}) == 30
    assert [row["message_id"] for row in rows[:3]] == ["upload-only", "live-32", "live-33"]
    assert (rows[0]["vendor"], rows[0]["amount"]) == ("Uploaded Utility", 75)
    assert (rows[1]["vendor"], rows[1]["amount"]) == ("Later upload", 55)
    assert (rows[2]["vendor"], rows[2]["amount"], rows[2]["currency"], rows[2]["flags"]) == (
        "Utility", 200, "USD", ["PRICE_HIKE"])
