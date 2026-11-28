"""Verify that bill history stays consistent and anomaly thresholds are exact."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from src.ledger import Ledger
from src.schemas import BillRecord, RawEmail

NOW = datetime(2026, 11, 28, tzinfo=UTC)


def email(message_id):
    return RawEmail(message_id=message_id, sender="", subject="Test bill", body="")


@pytest.fixture
def ledger(tmp_path):
    return Ledger(tmp_path / "bills.db")


def test_repeated_message_is_recorded_only_once(ledger):
    bill = BillRecord(vendor="Example Utility", amount=100)
    assert not ledger.is_processed("bill-1")
    assert ledger.record_bill(email("bill-1"), bill, recorded_at=NOW) == []
    assert ledger.is_processed("bill-1")
    assert ledger.record_bill(email("bill-1"), bill, recorded_at=NOW) is None
    with sqlite3.connect(ledger.path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM bills").fetchone() == (1,)


def test_concurrent_retries_record_only_once(ledger):
    bill = BillRecord(vendor="Example Utility", amount=100)
    with ThreadPoolExecutor(max_workers=2) as executor:
        attempts = [
            executor.submit(ledger.record_bill, email("bill-1"), bill, recorded_at=NOW)
            for _ in range(2)
        ]
        results = [attempt.result() for attempt in attempts]
    assert results.count([]) == results.count(None) == 1


@pytest.mark.parametrize(("amount", "flags"), [(110, []), (110.01, ["PRICE_HIKE"])])
def test_hike_must_exceed_ten_percent(ledger, amount, flags):
    baseline = BillRecord(vendor="Example Utility", amount=100)
    ledger.record_bill(email("last-month"), baseline, recorded_at=NOW - timedelta(days=30))
    bill = BillRecord(vendor="example utility", amount=amount)
    assert ledger.detect_anomalies(bill, today=NOW.date()) == flags
    assert ledger.record_bill(email("this-month"), bill, recorded_at=NOW) == flags


@pytest.mark.parametrize(("days", "flags"), [(7, ["DUPLICATE_CHARGE"]), (8, [])])
def test_duplicate_charge_window(ledger, days, flags):
    bill = BillRecord(vendor="Example Utility", amount=100)
    ledger.record_bill(email("original"), bill, recorded_at=NOW - timedelta(days=days))
    assert ledger.record_bill(email("different-message"), bill, recorded_at=NOW) == flags


@pytest.mark.parametrize(
    ("days", "trial", "flags"),
    [(0, True, ["FREE_TRIAL_EXPIRING"]), (5, True, ["FREE_TRIAL_EXPIRING"]),
     (6, True, []), (-1, True, []), (2, False, [])],
)
def test_trial_expiration_window(ledger, days, trial, flags):
    bill = BillRecord(
        vendor="Example Utility", amount=0, is_free_trial=trial,
        trial_end_date=NOW.date() + timedelta(days=days),
    )
    assert ledger.detect_anomalies(bill, today=NOW.date()) == flags
