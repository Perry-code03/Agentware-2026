"""Regression tests for Gmail batches containing bill and non-bill mail."""

import json

import pytest

from src import agent
from src.extraction import GeminiExtractor
from src.invoice_response import NotABill, UnusableBill, decode_bill
from src.ledger import Ledger
from src.policy import PolicyEngine
from src.schemas import RawEmail


def test_gemini_uses_structured_invoice_schema(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "fixture")
    extractor = GeminiExtractor(PolicyEngine())
    requests = []

    def post(operation, request, headers):
        requests.append(request)
        if operation == "countTokens":
            return {"totalTokens": 50}
        return {
            "usageMetadata": {"totalTokenCount": 60, "promptTokenCount": 50, "candidatesTokenCount": 10},
            "candidates": [{"content": {"parts": [{"text": '{"is_bill":false}'}]}}],
        }

    monkeypatch.setattr(extractor, "_post", post)
    with pytest.raises(NotABill):
        extractor.extract("message", 0)
    schema = requests[-1]["generationConfig"]["responseJsonSchema"]
    assert schema["required"] == ["is_bill"]
    assert not schema["additionalProperties"]


def test_unusable_gemini_bill_identifies_missing_amount():
    with pytest.raises(UnusableBill, match="amount: missing"):
        decode_bill('{"is_bill":true,"vendor":"Fixture","currency":"INR"}')


def test_mailbox_continues_and_deduplicates_unusable_messages(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "fixture")
    monkeypatch.setenv("BILLGUARD_VENDOR_CONTACTS", "{}")
    messages = [
        RawEmail(message_id="non-bill", sender="", subject="", body="A general billing announcement"),
        RawEmail(message_id="invalid", sender="", subject="", body="Incomplete renewal notice"),
        RawEmail(message_id="bill", sender="", subject="", body="Vendor: Utility\nTotal Due: INR 100"),
    ]
    attempts = []
    answers = [
        '{"is_bill":false}',
        '{"is_bill":true,"vendor":"Fixture","currency":"INR"}',
        '{"is_bill":true,"vendor":"Fixture","currency":"INR"}',
    ]

    def extract(self, clean, count):
        attempts.append(count)
        return decode_bill(answers[count])

    monkeypatch.setattr(agent.GeminiExtractor, "extract", extract)
    monkeypatch.setattr(agent, "fetch_unread_bills_imap", lambda **kwargs: messages)
    monkeypatch.setattr(agent, "finish_bill", lambda *args, **kwargs: None)
    ledger = Ledger(tmp_path / "history.db")
    watchdog = agent.BillGuard(ledger, local_actions_only=True, trace_dir=tmp_path)
    assert watchdog.run() == 1
    assert attempts == [0, 1, 2]
    assert ledger.is_processed("non-bill") and ledger.is_processed("bill")
    assert ledger.is_processed("invalid")
    events = [json.loads(line) for line in watchdog.trace.read_text().splitlines()]
    assert sum(item["state"] == "SKIPPED_NON_BILL" for item in events) == 2
    assert "local parser fallback" in watchdog.trace.read_text()
    assert events[-1]["state"] == "COMPLETE"
