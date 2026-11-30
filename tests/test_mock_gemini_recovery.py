"""Cover Gemini failures and subsequent Mock Mail polls."""

import httpx
import pytest

from src import agent, extraction
from src.ledger import Ledger
from src.mock_mail import has_unseen_mock, inject_test_email
from src.reports import latest_run_report


def _sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIL_MODE", "mock")
    monkeypatch.setenv("MOCK_MAIL_DIR", str(tmp_path / "mail"))
    monkeypatch.setenv("LLM_API_KEY", "fixture")
    monkeypatch.setenv("LLM_API_KEY_FALLBACK", " ")
    monkeypatch.setenv("LLM_MODEL", "gemini-3.5-flash-lite")
    inject_test_email("hike")
    return agent.BillGuard(
        Ledger(tmp_path / "ledger.db"), trace_dir=tmp_path / "traces",
        reminder_dir=tmp_path / "reminders", kill_flag=tmp_path / "kill.flag",
        require_gemini=True, local_actions_only=True, offline_pricing=True, notify_webhook=False,
    )


def test_mock_mail_gemini_503_preserves_unread_mail_then_recovers(tmp_path, monkeypatch):
    watcher = _sandbox(tmp_path, monkeypatch)

    def reject(url, **kwargs):
        return httpx.Response(503, request=httpx.Request("POST", url),
                              json={"error": {"status": "UNAVAILABLE"}})

    monkeypatch.setattr(extraction.httpx, "post", reject)
    assert watcher.run() == 0
    report = latest_run_report(watcher.run_id, watcher.ledger.path)
    assert report["status"] == "FAILED" and report["retryable"]
    assert report["llm_errors"] == ["Gemini countTokens returned HTTP 503 (UNAVAILABLE)"]
    assert "BILL_FAILED" in watcher.trace.read_text(encoding="utf-8")
    assert has_unseen_mock() and not watcher.ledger.is_processed(report["id"])

    def recover(self, text, count):
        self.model = "gemini-3.5-flash-lite"
        self.tokens += 42
        return extraction.extract_local(text)

    monkeypatch.setattr(extraction.GeminiExtractor, "extract", recover)
    monkeypatch.setattr("src.bill_actions.run_plan", lambda *args: None)
    assert watcher.run() == 1
    recovered = latest_run_report(watcher.run_id, watcher.ledger.path)
    assert recovered["id"] == report["id"]
    assert recovered["status"] == "COMPLETED" and recovered["tokens_used"] == 42
    assert watcher.ledger.is_processed(report["id"]) and not has_unseen_mock()


def test_strict_mock_mail_respects_gemini_non_bill_classification(tmp_path, monkeypatch):
    watcher = _sandbox(tmp_path, monkeypatch)

    def classify(self, request, count, **kwargs):
        return {"parts": [{"text": '{"is_bill":false}'}]}

    monkeypatch.setattr(extraction.GeminiExtractor, "generate", classify)
    assert watcher.run() == 0
    assert "SKIPPED_NON_BILL" in watcher.trace.read_text(encoding="utf-8")
    assert not has_unseen_mock() and watcher.ledger.burn_rate() == {}


@pytest.mark.parametrize("terms", [
    "Trial End Date: 2026-02-31\nPayable today: INR 0\nPost-Trial Auto-Charge: INR 649",
    "Trial End Date: 2026-12-02\nPayable today: INR 0\nPost-Trial Auto-Charge: USD 649",
    "Payable today: INR 0\nPost-Trial Auto-Charge: INR 649",
    "Trial End Date: 2026-12-02\nPayable today: INR 49\nPost-Trial Auto-Charge: INR 649",
])
def test_incomplete_or_conflicting_terms_do_not_override_validated_model_fields(monkeypatch, terms):
    from src.policy import PolicyEngine

    extractor = extraction.GeminiExtractor(PolicyEngine())
    reply = {"parts": [{"text": '{"is_bill":true,"vendor":"Fixture","amount":49,"currency":"INR"}'}]}
    monkeypatch.setattr(extractor, "generate", lambda *args, **kwargs: reply)
    bill = extractor.extract(terms, 0)
    assert bill.amount == 49 and not bill.is_free_trial and bill.trial_end_date is None
