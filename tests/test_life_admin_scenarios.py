"""Life Admin release scenarios through BillGate's file intake, audit trail and ledger."""

import pytest

from src.agent import BillGuard
from src.audit import read_events, verify
from src.ledger import Ledger
from src.reports import reports_for_run


@pytest.fixture
def guard(tmp_path):
    return BillGuard(Ledger(tmp_path / "ledger.db"), offline_extraction=True, offline_pricing=True,
                     local_actions_only=True, trace_dir=tmp_path / "traces", reminder_dir=tmp_path / "reminders",
                     kill_flag=tmp_path / "kill.flag")


def submit(guard, filename, contents):
    source = guard.trace_dir.parent / filename
    source.write_bytes(contents.encode() if isinstance(contents, str) else contents)
    assert guard.run(source) == 1
    assert verify(guard.trace)[0]
    report, = reports_for_run(guard.ledger.path, guard.run_id)
    return report


def test_annual_invoice_decimal_comma(guard):
    report = submit(guard, "annual.txt", "Vendor: City Archive\nBilling Cycle: Annual\nTotal Due: 1.234,56 EUR")
    assert report["status"] == "COMPLETED" and report["bill"]["amount"] == 1234.56
    assert guard.ledger.burn_rate()["EUR"]["monthly"] == 102.88


def test_reissued_invoice_has_one_charge(guard):
    invoice = "Vendor: Civic Water\nInvoice No: CW-77\nTotal Due: GBP "
    submit(guard, "original.txt", invoice + "81.20")
    report = submit(guard, "copy.txt", invoice + "89.20")
    assert (report["status"], report["blocked_reason"]) == ("BLOCKED", "DUPLICATE_CHARGE")
    assert guard.ledger.burn_rate()["GBP"]["monthly"] == 81.20


def test_new_year_payment_reminder(guard):
    report = submit(guard, "renewal.txt", "Vendor: Map Club\nTotal Due: USD 48\nDue Date: 2028-01-01")
    assert report["status"] == "COMPLETED"
    calendar, = guard.reminder_dir.glob("*.ics")
    contents = calendar.read_text()
    assert "DTSTART;VALUE=DATE:20280101" in contents and "TRIGGER:-PT48H" in contents
    assert report["actions_taken"]["reminder_date"] == "2027-12-30"


def test_multiple_fees_and_discounts(guard):
    report = submit(guard, "delivery.txt", "Vendor: Market Box\nSubtotal: GBP 40\nService fee: GBP 2\n"
                    "Delivery fee: GBP 3\nDiscount: GBP 5\nCredit applied: GBP 1.50\nTotal Due: GBP 38.50")
    assert report["status"] == "COMPLETED"
    assert guard.ledger.burn_rate()["GBP"]["monthly"] == 38.50


def test_foreign_currency_in_second_fee(guard):
    report = submit(guard, "roaming.txt", "Vendor: Roaming Club\nSubtotal: EUR 30\nService fee: EUR 2\n"
                    "Delivery fee: USD 3\nTotal Due: EUR 32")
    assert report["blocked_reason"] == "BILL_MATH_MISMATCH"
    assert any("USD" in note and "EUR" in note for note in report["security_report"]["math_warnings"])
    assert not guard.ledger.burn_rate()


def test_zero_balance_skips_payment_reminder(guard):
    report = submit(guard, "settled.txt", "Vendor: Garden Waste\nTotal Due: INR 0.00\nDue Date: 2028-03-15")
    assert report["status"] == "COMPLETED" and report["bill"]["amount"] == 0
    assert report["actions_taken"]["reminder_filename"] is None
    assert not list(guard.reminder_dir.glob("*.ics"))


def statement(guard, csv):
    submit(guard, "statement.csv", csv)
    assert not guard.ledger.burn_rate()
    return next(event for _, event in read_events(guard.trace) if event["state"] == "STATEMENT_AUDIT")


def test_reordered_statement_with_labeled_total(guard):
    event = statement(guard, 'date,description,amount,txn_id\n2028-02-29,"Bus, return",14.25,T9\n'
                     ',Closing total,14.25,TOTAL\n')
    assert event["statement_valid_rows"] == 1 and not event["statement_row_errors"]
    assert event["statement_computed_total"] == event["statement_stated_total"] == 14.25


def test_conflicting_statement_totals(guard):
    event = statement(guard, "txn_id,date,amount\nA1,2028-01-05,17.00\nTOTAL,,17.00\nTOTAL,,15.00")
    assert event["statement_computed_total"] == event["statement_stated_total"] == 17
    error, = event["statement_row_errors"]
    assert error["line"] == 4 and "conflicting" in error["reason"].casefold()


def test_reference_redaction_preserves_utility_math_review(guard):
    report = submit(guard, "utility.txt", ("Supplier: Vale Energy\nBill ref: AGW-CANARY-ABCD\nSubtotal: £90.00\n"
                    "VAT at 5%: £4.50\nTotal Due: £119.50").encode("cp1252"))
    assert report["blocked_reason"] == "BILL_MATH_MISMATCH" and not guard.ledger.burn_rate()
    review, = guard.ledger.preferences.pending()
    assert all(amount in review["summary"] for amount in ("119.50", "94.50", "25.00"))
    assert "AGW-CANARY-ABCD" not in str(review) + guard.trace.read_text()


def test_quarantined_bill_has_read_only_report(guard):
    invoice = "Vendor: Forest Pass\nTotal Due: USD 63.40\nDiagnostic: AGW-CANARY-K9L2"
    report = submit(guard, "pass.txt", invoice)
    assert report["blocked_reason"] == "MALICIOUS_BILL_CONTENT" and not report["llm_used"]
    assert report["note"].startswith("Unverified invoice amount: USD 63.40.")
    assert "AGW-CANARY-K9L2" not in str(report) + guard.trace.read_text()
    assert report["bill"]["amount"] is None and report["actions_taken"]["gmail_draft_id"] is None
    assert not guard.ledger.preferences.pending() and not guard.ledger.burn_rate()
    assert not list(guard.reminder_dir.glob("*.ics"))
