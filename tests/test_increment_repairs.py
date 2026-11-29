"""Exercise financial evidence, durable mock intake, and operator-only resets."""

from contextlib import closing
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from src import agent, bill_actions, mock_gmail, preferences, pricing
from src.audit import last_event, verify
from src.guardrails_nod import verify_bill_provenance
from src.ledger import Ledger
from src.mock_portal import stage_switch_form
from src.monitor import create_app
from src.schemas import BillRecord
from src.supervisor import RunSupervisor


@pytest.mark.parametrize(("visible", "currency", "amount", "matches"), [
    ("9,99 €", "EUR", 9.99, True), ("EUR 1.299,95", "EUR", 1299.95, True),
    ("INR 1,299.95", "INR", 1299.95, True), ("USD 9.99", "EUR", 9.99, False),
    ("EUR 109.99", "EUR", 9.99, False), ("EUR 9.99", "EUR", 9, False),
    ("Invoice #999", "EUR", 999, False),
])
def test_amount_evidence(visible, currency, amount, matches):
    result = verify_bill_provenance(
        f"Vendor: Example Fiber\nTotal Due: {visible}",
        BillRecord(vendor="Example Fiber", currency=currency, amount=amount),
    )
    assert result.verified is matches
    if matches:
        assert visible in result.quote


def test_mock_bill_retries_once_and_approval_stays_local(tmp_path, monkeypatch):
    monkeypatch.setenv("MOCK_GMAIL_DB", str(tmp_path / "mock.db"))
    monkeypatch.setenv("LLM_API_KEY", "fixture")
    for name in ("IMAP_HOST", "IMAP_USER", "IMAP_APP_PASSWORD", "DISCORD_WEBHOOK_URL"):
        monkeypatch.setenv(name, "fixture")
    blocked = Mock(side_effect=AssertionError("Unexpected live adapter"))
    monkeypatch.setattr(agent.GeminiExtractor, "extract", blocked)
    monkeypatch.setattr(pricing, "_keenable", blocked)
    monkeypatch.setattr(pricing, "_ddgs", blocked)
    monkeypatch.setattr(bill_actions, "send_webhook_alert", blocked)
    monkeypatch.setattr(preferences, "save_gmail_draft", blocked)
    mock_gmail.set_mode("mock")
    item = mock_gmail.enqueue_mock_bill("hike")
    ledger = Ledger(tmp_path / "ledger.db")

    def worker():
        return agent.BillGuard(ledger, trace_dir=tmp_path / "traces", reminder_dir=tmp_path / "reminders",
                               kill_flag=tmp_path / "kill.flag")

    with monkeypatch.context() as patch:
        patch.setattr(ledger.jobs, "complete", Mock(side_effect=OSError("interrupted before commit")))
        assert worker().run() == 0
    assert mock_gmail.has_unseen()
    assert ledger.jobs.pending(item["message_id"])
    assert worker().run() == 1
    assert not mock_gmail.has_unseen()
    assert worker().run() == 0
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT COUNT(*) FROM bills").fetchone() == (1,)
        assert db.execute("SELECT COUNT(*) FROM staged_switches").fetchone() == (1,)
    assert len(list((tmp_path / "reminders").glob("*.ics"))) == 1
    pending, = ledger.preferences.pending()
    assert pending["action_type"] == "mock_gmail_draft"
    mock_gmail.set_mode("real")
    resolved = ledger.preferences.resolve(pending["id"], True, tmp_path / "drafts", tmp_path / "traces")
    assert not resolved["gmail_draft_appended"]
    assert len(mock_gmail.snapshot()["drafts"]) == 1
    blocked.assert_not_called()


def test_inbox_acknowledges_completed_message_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("MOCK_GMAIL_DB", str(tmp_path / "mock.db"))
    mock_gmail.set_mode("mock")
    for _ in range(4):
        mock_gmail.enqueue_mock_bill("normal")
    last = mock_gmail.enqueue_mock_bill("trial")["message_id"]
    messages = mock_gmail.fetch_unseen(is_processed=lambda message_id: message_id != last, limit=1)
    assert [item.message_id for item in messages] == [last]
    assert [row["message_id"] for row in mock_gmail.snapshot()["inbox"] if not row["seen"]] == [last]


def test_resets_require_confirmation_and_leave_a_trace(tmp_path, monkeypatch):
    monkeypatch.setenv("MOCK_GMAIL_DB", str(tmp_path / "mock.db"))
    mock_gmail.enqueue_mock_bill("normal")
    runner = RunSupervisor(db=tmp_path / "ledger.db", traces=tmp_path / "traces",
                           kill_flag=tmp_path / "kill.flag")
    with TestClient(create_app(runner), base_url="http://localhost") as client:
        for endpoint in ("/ledger/reset", "/mock-gmail/clear"):
            assert client.post(endpoint).status_code == 422
        assert mock_gmail.has_unseen()
        response = client.post("/ledger/reset", json={"confirm": "reset ledger"})
        assert response.status_code == 200 and response.json()["reset"]
        assert not mock_gmail.has_unseen()
    trace, = runner.traces.glob("*.jsonl")
    assert verify(trace)[0] and last_event(trace)["state"] == "COMPLETE"


def test_staged_portal_uses_the_matching_ledger_and_escapes_text(tmp_path):
    runner = RunSupervisor(db=tmp_path / "history.db", traces=tmp_path / "traces")
    fields = dict(current_plan="City & Home", current_monthly=100, target_provider="Alternative",
                  target_plan="Fiber", target_monthly=60, currency="EUR", annual_savings=480)
    live = stage_switch_form(runner.db, run_id="live", vendor="Original", **fields)
    upload = stage_switch_form(runner.upload_db, run_id="upload", vendor='East & "West"', **fields)
    assert live["id"] == upload["id"]
    with TestClient(create_app(runner), base_url="http://localhost") as client:
        response = client.get(upload["portal_url"])
        assert response.status_code == 200 and "East &amp; &quot;West&quot;" in response.text
        assert "Original" in client.get(live["portal_url"]).text
        assert client.get("/mock-portal/999").status_code == 404
