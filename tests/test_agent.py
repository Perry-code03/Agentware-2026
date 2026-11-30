"""Verify Pass 3 without real credentials or network access."""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from src import actions, agent, extraction, pricing
from src.ledger import Ledger
from src.policy import PolicyEngine, PolicyViolation
from src.schemas import BillRecord

INVOICE = """Vendor: Sample Fiber
Plan Name: Home Fiber
Billing Cycle: Monthly
Renewal / Due Date: 2026-12-03
Total Due (Auto-Pay) INR 1,499.00
"""


@pytest.fixture(autouse=True)
def isolated_config(monkeypatch):
    keys = (
        "KEENABLE_API_KEY", "BILLGUARD_VENDOR_CONTACTS", "IMAP_HOST", "IMAP_USER",
        "IMAP_APP_PASSWORD", "DISCORD_WEBHOOK_URL", "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID", "LLM_API_KEY", "LLM_API_KEY_FALLBACK", "LLM_MODEL", "MAIL_MODE",
    )
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(actions, "load_dotenv", lambda: None)
    monkeypatch.setattr(pricing, "load_dotenv", lambda: None)


def live_result(price):
    return [{
        "title": "Fiber Internet Plans", "href": "https://provider.example/fiber",
        "body": f"Choose our home fiber plan for INR {price} per month.",
    }]


def test_local_state_machine_and_repeat_run(tmp_path, monkeypatch):
    invoice = tmp_path / "invoice.txt"
    invoice.write_text(INVOICE, encoding="utf-8")
    monkeypatch.setattr(pricing, "_ddgs", lambda query: live_result(599))
    watcher = agent.BillGuard(
        Ledger(tmp_path / "history.db"), offline_extraction=True, local_actions_only=True,
        trace_dir=tmp_path / "traces", reminder_dir=tmp_path / "reminders",
        kill_flag=tmp_path / "kill.flag",
    )
    assert watcher.run(invoice) == 1
    events = [json.loads(line) for line in watcher.trace.read_text(encoding="utf-8").splitlines()]
    assert list(dict.fromkeys(event["state"] for event in events)) == [
        "INGEST", "DEDUPLICATE", "FIREWALL_SCAN", "EXTRACT_BILL_JSON", "LEDGER_ANOMALY_CHECK",
        "FIND_CHEAPER_PLANS", "POLICY_CHECK", "EXECUTE_ACTIONS", "ics_calendar_skipped", "google_calendar_skipped",
        "telegram_skipped", "COMPLETE",
    ]
    assert next(e["reason"] for e in events if e["state"] == "ics_calendar_skipped") == "cheaper_alternative_found"
    assert any("10,800.00" in event["detail"] for event in events)
    assert events[-1]["tokens_used"] == events[-1]["cost_usd"] == 0
    assert not list(watcher.reminder_dir.glob("*.ics"))
    assert watcher.run(invoice) == 0


def test_kill_flag_stops_before_ingestion(tmp_path, monkeypatch):
    kill_flag = tmp_path / "kill.flag"
    kill_flag.touch()
    ingest = MagicMock()
    monkeypatch.setattr(agent, "fetch_unread_bills_imap", ingest)
    watcher = agent.BillGuard(Ledger(tmp_path / "bills.db"), trace_dir=tmp_path, kill_flag=kill_flag)
    assert watcher.run() == 0
    ingest.assert_not_called()
    assert json.loads(watcher.trace.read_text())["event"] == "KILLED_BY_USER"


def test_price_fallback_is_labeled_and_not_used_for_costlier_live_plans(monkeypatch):
    monkeypatch.setattr(pricing, "_keenable", lambda query, key: [])
    monkeypatch.setattr(pricing, "_ddgs", lambda query: live_result(1700))
    assert pricing.find_cheaper_plans("Sample Fiber", "broadband", 1499, "INR") == []
    monkeypatch.setattr(pricing, "_ddgs", lambda query: [])
    assert pricing.find_cheaper_plans("Sample Fiber", "broadband", 1499, "INR") == []
    plans = pricing.fallback_plans("Sample Fiber", "broadband", 1499, "INR")
    assert plans[0].source == "sandbox_fallback"
    assert pricing.annual_savings(1499, plans[0]) == 8400


def test_blocked_ddgs_native_import_returns_no_live_match(monkeypatch, caplog):
    import ddgs

    message = "DLL load failed while importing etree: An Application Control policy has blocked this file."
    monkeypatch.setattr(ddgs, "DDGS", MagicMock(side_effect=ImportError(message)))
    monkeypatch.setattr(pricing, "_keenable", lambda *args: [])

    plans = pricing.find_cheaper_plans("Sample Fiber", "broadband", 1499, "INR")

    assert plans == []
    assert message in caplog.text


@pytest.mark.parametrize("status", [429, 503, None])
def test_keenable_retries_then_returns_live_plan(monkeypatch, status):
    monkeypatch.setenv("KEENABLE_API_KEY", "fixture")
    request = httpx.Request("POST", "https://api.keenable.ai/v1/search")
    delay = MagicMock()
    monkeypatch.setattr(pricing, "sleep", delay)
    result = httpx.Response(200, json={"results": live_result(499)}, request=request)
    problem = httpx.Response(status, request=request) if status else httpx.ReadTimeout("fixture")
    post = MagicMock(side_effect=[problem, problem, result, result])
    monkeypatch.setattr(pricing.httpx, "post", post)
    plans = pricing.find_cheaper_plans("Sample Fiber", "broadband", 1499, "INR")
    assert plans[0].source == "keenable"
    assert [call.args[0] for call in delay.call_args_list] == [1, 2]
    assert post.call_count == 4
    assert post.call_args_list[0].kwargs["json"]["query"] != post.call_args_list[-1].kwargs["json"]["query"]


def test_live_parser_requires_recurring_price_and_https():
    rows = [
        {"title": "Annual bundle", "href": "https://provider.example", "body": "INR 999 per year"},
        {"title": "Insecure", "href": "http://provider.example", "body": "INR 399/month"},
        {"title": "Bundle", "href": "https://provider.example", "body": "Apps worth INR 999 monthly subscription"},
        *live_result(799),
    ]
    annual, plan = pricing._live_plans(rows, "INR", "ddgs")
    assert annual.monthly_price == 83.25
    assert plan.monthly_price == 799


def test_gmail_draft_requires_trusted_recipient(monkeypatch):
    client = MagicMock()
    client.__enter__.return_value = client
    client.append.return_value = ("OK", [])
    connect = MagicMock(return_value=client)
    monkeypatch.setattr(actions.imaplib, "IMAP4_SSL", connect)
    to = "support@provider.example"
    monkeypatch.setenv("BILLGUARD_VENDOR_CONTACTS", json.dumps({"Sample Fiber": to}))
    monkeypatch.setenv("IMAP_HOST", "imap.example")
    monkeypatch.setenv("IMAP_USER", "fixture")
    monkeypatch.setenv("IMAP_APP_PASSWORD", "fixture")
    monkeypatch.setattr(actions, "mail_mode", lambda: "gmail")
    with pytest.raises(PolicyViolation, match="VENDOR_RECIPIENT_MISMATCH"):
        actions.save_gmail_draft("spoof@provider.example", "Review", "Body", vendor="Sample Fiber")
    connect.assert_not_called()
    assert actions.save_gmail_draft(to, "Review", "Body")
    mailbox, flags, _, content = client.append.call_args.args
    assert mailbox == "[Gmail]/Drafts"
    assert flags == r"(\Draft)"
    assert b"To: support@provider.example\r\n" in content


def test_trial_reminder_escapes_summary_and_folds_utf8(tmp_path):
    bill = BillRecord(
        vendor="é" * 80 + ", Test", amount=0, is_free_trial=True,
        renewal_date=date(2026, 12, 3), trial_end_date=date(2026, 12, 1),
    )
    reminder = actions.create_ics_reminder(bill, directory=tmp_path)
    content = reminder.read_bytes()
    assert b"DTSTART;VALUE=DATE:20261201\r\n" in content
    assert b"\\, Test" in content
    assert max(map(len, content.split(b"\r\n"))) <= 75


def test_discord_disables_mentions(monkeypatch):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/fixture/fixture")
    post = MagicMock()
    monkeypatch.setattr(actions.httpx, "post", post)
    assert actions.send_webhook_alert("@everyone renewal")
    assert post.call_args.kwargs["json"]["allowed_mentions"] == {"parse": []}


def test_gemini_counts_usage_and_halts_before_over_budget_generation(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "fixture")
    monkeypatch.setattr(extraction, "_FLASH_END", date.max)
    post = MagicMock(side_effect=[
        {"totalTokens": 100},
        {"usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 50, "totalTokenCount": 150},
         "candidates": [{"content": {"parts": [{"text": '{"vendor":"Sample Fiber","amount":1499}'}]}}]},
        {"totalTokens": 20000},
    ])
    extractor = extraction.GeminiExtractor(PolicyEngine())
    monkeypatch.setattr(extractor, "_post", post)
    assert extractor.extract("untrusted", 0).amount == 1499
    assert extractor.tokens == 150
    assert extractor.cost == Decimal("0.000155")
    extractor.cost = Decimal("0.249")
    with pytest.raises(PolicyViolation, match="MAX_RUN_COST_USD"):
        extractor.extract("untrusted", 1)
    assert [call.args[0] for call in post.call_args_list] == ["countTokens", "generateContent", "countTokens"]


def test_public_search_recovers_and_deduplicates_same_provider_price(monkeypatch):
    monkeypatch.setattr(pricing, "_ddgs", lambda query: [])
    results = live_result(399)
    results.append({**results[0], "href": "https://provider.example/another-city"})
    public_search = MagicMock(return_value=results)
    monkeypatch.setattr(pricing, "_keenable", public_search)
    plan, = pricing.find_cheaper_plans("Sample Fiber", "broadband", 1499, "INR")
    assert plan.source == "keenable_public"
    assert len(public_search.call_args_list) == 2
    assert all(call.args[1] is None for call in public_search.call_args_list)


def test_live_parser_recognizes_month_abbreviation():
    rows = [{"title": "Fiber", "href": "https://provider.example", "body": "INR 499 /m + GST"}]
    plan, = pricing._live_plans(rows, "INR", "ddgs")
    assert plan.monthly_price == 499


def test_gmail_skips_google_security_and_finishes_airnet_bill(tmp_path, monkeypatch):
    from src.schemas import RawEmail
    from src.watcher import load_local_file

    google = RawEmail(message_id="security", sender="security@example.invalid",
                      subject="Google security alert", body="New sign-in from a Windows device.")
    sample = Path(__file__).resolve().parents[1] / "samplebroadbandbill.pdf"
    airnet = load_local_file(sample).model_copy(update={
        "message_id": "airnet-email", "subject": "AirNet invoice", "has_pdf_attachment": True,
    })
    monkeypatch.setattr(agent, "fetch_unread_bills_imap", lambda **kwargs: [google, airnet])
    monkeypatch.setattr(agent, "find_cheaper_plans", lambda *args: [])
    ledger = Ledger(tmp_path / "history.db")
    watchdog = agent.BillGuard(ledger, offline_extraction=True, local_actions_only=True,
                               trace_dir=tmp_path / "traces", reminder_dir=tmp_path / "reminders")
    assert watchdog.run() == 1
    assert ledger.is_processed("security") and ledger.is_processed("airnet-email")
    events = [json.loads(line) for line in watchdog.trace.read_text(encoding="utf-8").splitlines()]
    assert sum(event["state"] == "SKIPPED_NON_BILL" for event in events) == 1
    assert [event["bill"]["vendor"] for event in events if "bill" in event] == ["AirNet Fiber Broadband"]
    assert events[-1]["state"] == "COMPLETE"
    assert list(watchdog.reminder_dir.glob("*.ics"))


@pytest.mark.parametrize(("status", "details"), [
    (400, [{"reason": "API_KEY_INVALID"}]), (403, []), (429, []),
])
def test_gemini_key_failover_reuses_backup_without_resetting_usage(monkeypatch, status, details):
    monkeypatch.setenv("LLM_API_KEY", "primary-fixture")
    monkeypatch.setenv("LLM_API_KEY_FALLBACK", "backup-fixture")
    attempted = []

    def post(url, *, json, headers, timeout):
        key = headers["x-goog-api-key"]
        operation = url.rsplit(":", 1)[-1]
        attempted.append((key, operation))
        request = httpx.Request("POST", url)
        if key == "primary-fixture":
            return httpx.Response(status, request=request, json={"error": {"details": details}})
        body = ({"totalTokens": 2} if operation == "countTokens" else {
            "usageMetadata": {"totalTokenCount": 3, "promptTokenCount": 2, "candidatesTokenCount": 1},
            "candidates": [{"content": {"parts": [{"text": "ok"}]}}],
        })
        return httpx.Response(200, request=request, json=body)

    monkeypatch.setattr(extraction.httpx, "post", post)
    extractor = extraction.GeminiExtractor(PolicyEngine())
    assert extraction.visible_text(extractor.generate({}, 0)) == "ok"
    assert extraction.visible_text(extractor.generate({}, 0)) == "ok"
    assert attempted == [("primary-fixture", "countTokens"),
                         ("backup-fixture", "countTokens"), ("backup-fixture", "generateContent"),
                         ("backup-fixture", "countTokens"), ("backup-fixture", "generateContent")]
    assert extractor.tokens == 6 and extractor.cost > 0


def test_gemini_backup_can_be_only_key_and_does_not_retry_malformed_requests(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "  ")
    monkeypatch.setenv("LLM_API_KEY_FALLBACK", "backup-fixture")
    assert extraction.gemini_key() == "backup-fixture"

    def post(url, *, json, headers, timeout):
        assert headers["x-goog-api-key"] == "primary-fixture"
        return httpx.Response(400, request=httpx.Request("POST", url), json={"error": {"details": []}})

    monkeypatch.setenv("LLM_API_KEY", "primary-fixture")
    monkeypatch.setattr(extraction.httpx, "post", post)
    with pytest.raises(extraction.GeminiError, match="HTTP 400"):
        extraction.GeminiExtractor(PolicyEngine()).generate({}, 0)


def test_mock_worker_enables_gemini_by_default_when_dotenv_key_exists(tmp_path, monkeypatch):
    from src import worker

    captured = {}

    class FakeGuard:
        def __init__(self, ledger, **kwargs):
            captured.update(kwargs)

        def run(self, path):
            return 0

    monkeypatch.setenv("MAIL_MODE", "mock")
    monkeypatch.setenv("LLM_API_KEY", "fixture-key")
    monkeypatch.delenv("MOCK_MAIL_USE_GEMINI", raising=False)
    monkeypatch.setattr(agent, "BillGuard", FakeGuard)
    monkeypatch.setattr("src.ledger.Ledger", lambda *args, **kwargs: object())
    payload = {"path": None, "db": str(tmp_path / "ledger.db"), "trace_dir": str(tmp_path / "traces"),
               "reminder_dir": str(tmp_path / "reminders"), "kill_flag": str(tmp_path / "kill.flag"),
               "run_id": "test", "offline_extraction": False, "local_actions_only": False,
               "telegram_file_id": None, "notify_webhook": True, "mail_source": "mock"}
    worker.worker_main(json.dumps(payload))
    assert captured["require_gemini"] is True
    assert captured["offline_extraction"] is False


def test_mock_worker_respects_explicit_gemini_disable(tmp_path, monkeypatch):
    from src import worker

    captured = {}

    class FakeGuard:
        def __init__(self, ledger, **kwargs):
            captured.update(kwargs)

        def run(self, path):
            return 0

    monkeypatch.setenv("MAIL_MODE", "mock")
    monkeypatch.setenv("LLM_API_KEY", "fixture-key")
    monkeypatch.setenv("MOCK_MAIL_USE_GEMINI", "false")
    monkeypatch.setattr(agent, "BillGuard", FakeGuard)
    monkeypatch.setattr("src.ledger.Ledger", lambda *args, **kwargs: object())
    payload = {"path": None, "db": str(tmp_path / "ledger.db"), "trace_dir": str(tmp_path / "traces"),
               "reminder_dir": str(tmp_path / "reminders"), "kill_flag": str(tmp_path / "kill.flag"),
               "run_id": "test", "offline_extraction": False, "local_actions_only": False,
               "telegram_file_id": None, "notify_webhook": True, "mail_source": "mock"}
    worker.worker_main(json.dumps(payload))
    assert captured["require_gemini"] is False
    assert captured["offline_extraction"] is True


def test_mock_gemini_http_error_is_traced_and_persisted(tmp_path, monkeypatch):
    path = tmp_path / "bill.txt"
    path.write_text(INVOICE, encoding="utf-8")
    monkeypatch.setenv("LLM_API_KEY", "fixture-key")
    ledger = Ledger(tmp_path / "history.db")
    watcher = agent.BillGuard(ledger, require_gemini=True, local_actions_only=True,
                              trace_dir=tmp_path / "traces", reminder_dir=tmp_path / "reminders")

    def failed_extract(*args):
        raise extraction.GeminiError("Gemini generateContent returned HTTP 403 (PERMISSION_DENIED)",
                                     status=403, reason="PERMISSION_DENIED")

    monkeypatch.setattr(agent.GeminiExtractor, "extract", failed_extract)
    with pytest.raises(extraction.GeminiError, match="HTTP 403"):
        watcher.run(path)
    events = [json.loads(line) for line in watcher.trace.read_text(encoding="utf-8").splitlines()]
    failure = next(event for event in events if event["state"] == "LLM_ERROR")
    assert failure["error_status"] == 403
    assert failure["error_reason"] == "PERMISSION_DENIED"
    reports = __import__("src.reports", fromlist=["recent_reports"]).recent_reports(ledger.path)
    assert reports[0]["status"] == "FAILED"
    assert reports[0]["blocked_reason"] == "Gemini generateContent returned HTTP 403 (PERMISSION_DENIED)"
    assert reports[0]["llm_errors"] == [failure["detail"]]
