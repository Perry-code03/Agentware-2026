"""Check the failure modes that previously interrupted unattended work."""

import pytest

from src import agent as agent_module
from src import bill_actions
from src.agent import BillGuard
from src.extraction import GeminiError
from src.invoice_math import audit_bill_math
from src.ledger import Ledger
from src.local_extraction import extract_local
from src.schemas import RawEmail
from src.statement import audit_csv_statement


def _agent(tmp_path, *, no_model=True):
    return BillGuard(
        Ledger(tmp_path / "ledger.db"), offline_extraction=no_model,
        trace_dir=tmp_path / "traces", reminder_dir=tmp_path / "reminders", kill_flag=tmp_path / "kill.flag",
        notify_webhook=False,
    )


def _bill():
    return "Vendor: Example Broadband\nTotal Due: INR 399.00\nDue Date: 2026-12-31\n"


def test_mail_batch_isolates_non_bill_and_corrupt_attachment(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_module, "find_cheaper_plans", lambda *args: [])
    items = [
        RawEmail(message_id="ordinary-email", sender="", subject="Newsletter", body="No bill here."),
        RawEmail(message_id="broken", sender="", subject="", body="", ingest_error="Corrupt PDF"),
        RawEmail(message_id="working", sender="", subject="Broadband", body=_bill()),
    ]
    monkeypatch.setattr(agent_module, "fetch_unread_bills_imap",
                        lambda *, is_processed: [item for item in items if not is_processed(item.message_id)])
    handler = _agent(tmp_path)
    assert handler.run() == 2
    assert [item["action_type"] for item in handler.ledger.preferences.pending()].count("review_bill") == 1
    assert "SKIPPED_NON_BILL" in handler.trace.read_text(encoding="utf-8")
    assert handler.ledger.burn_rate()["INR"]["monthly"] == 399
    assert handler.run() == 0


def test_resume_after_price_failure_creates_reminder_only_after_pricing(tmp_path, monkeypatch):
    monkeypatch.setenv("BILLGUARD_VENDOR_CONTACTS", '{"Example Broadband":"billing@example.invalid"}')
    path = tmp_path / "bill.txt"
    path.write_text(_bill(), encoding="utf-8")
    from src.watcher import load_local_file

    message_id = load_local_file(path).message_id
    handler = _agent(tmp_path)

    def unavailable(*args):
        raise OSError("simulated interruption")

    monkeypatch.setattr(agent_module, "find_cheaper_plans", unavailable)
    with pytest.raises(OSError):
        handler.run(path)
    assert not list(handler.reminder_dir.glob("*.ics"))
    assert not handler.ledger.is_processed(message_id)
    assert handler.ledger.jobs.pending(message_id) is not None

    monkeypatch.setattr(agent_module, "find_cheaper_plans", lambda *args: [])
    restarted = _agent(tmp_path)
    assert restarted.run(path) == 1
    assert restarted.ledger.jobs.pending(message_id) is None
    assert restarted.ledger.is_processed(message_id)
    assert len(list(handler.reminder_dir.glob("*.ics"))) == 1
    assert restarted.ledger.burn_rate()["INR"]["monthly"] == 399
    assert restarted.run(path) == 0


@pytest.mark.parametrize("behavior", ["empty", "timeout"])
def test_gemini_degradation_still_creates_reminder(tmp_path, monkeypatch, behavior):
    monkeypatch.setenv("LLM_API_KEY", "mock-gemini")
    monkeypatch.setattr(agent_module, "find_cheaper_plans", lambda *args: [])
    handler = _agent(tmp_path, no_model=False)
    path = tmp_path / "bill.txt"
    path.write_text(_bill(), encoding="utf-8")

    def fake_extract(self, text, count):
        if behavior == "timeout":
            raise GeminiError("Model timed out")
        return extract_local(text)

    def fake_plan(*args):
        if behavior == "timeout":
            raise GeminiError("Planner timed out")

    monkeypatch.setattr(agent_module.GeminiExtractor, "extract", fake_extract)
    monkeypatch.setattr(bill_actions, "run_plan", fake_plan)
    monkeypatch.setattr(bill_actions.BillTools, "call", lambda *args: {})
    assert handler.run(path) == 1
    assert len(list(handler.reminder_dir.glob("*.ics"))) == 1


def test_invoice_discounts_and_mixed_currencies():
    text = "Vendor: Example Broadband\nTotal Due: GBP 95\nSubtotal: GBP 100\nDiscount: GBP 10\nService fee: GBP 5\n"
    assert audit_bill_math(text, extract_local(text)) == []
    mixed = text.replace("Service fee: GBP", "Service fee: EUR")
    assert "EUR" in audit_bill_math(mixed, extract_local(mixed))[0]


def test_statement_preserves_physical_lines_and_rejects_missing_nonfinite_values():
    review = audit_csv_statement("txn_id,date,amount\n\nT1,2026-11-01,NaN\n,2026-11-02,8\nT3,2026-11-04,5")
    assert [entry["line"] for entry in review.row_errors] == [3, 4]
    assert review.computed_total == 5
