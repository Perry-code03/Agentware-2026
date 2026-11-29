"""Verify Telegram polling, intake, replies, and shared kill behaviour."""

import asyncio
import json
from contextlib import suppress
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from src import agent, monitor, telegram_api, telegram_bot
from src.ledger import read_burn
from src.supervisor import RunSupervisor, worker_main
from src.telegram_api import TelegramAPI, TelegramError

TOKEN = "123:fixture"
CHAT_ID = 42


def accepted(payload):
    return httpx.Response(200, json={"ok": True, "result": payload})


def private_message(**fields):
    return {"chat": {"type": "private", "id": CHAT_ID}, **fields}


def test_poll_authorizes_private_chat_and_keeps_kill_available(tmp_path):
    async def scenario():
        sent, offsets = [], []
        waiting = asyncio.Event()

        async def telegram(request):
            method = request.url.path.rsplit("/", 1)[-1]
            payload = json.loads(request.content)
            if method == "getUpdates":
                offsets.append(payload["offset"])
                assert payload["timeout"] == 25
                if len(offsets) > 1:
                    waiting.set()
                    await asyncio.Event().wait()
                return accepted([
                    {"update_id": 5, "message": {"chat": {"type": "private", "id": 99}, "text": "/kill"}},
                    {"update_id": 6, "message": {"chat": {"type": "group", "id": CHAT_ID}, "text": "/kill"}},
                    {"update_id": 7, "message": private_message(text="/kill@BillGuardBot")},
                    {"update_id": 8, "message": private_message(text="/status")},
                ])
            sent.append(payload)
            return accepted({})

        runner = RunSupervisor(db=tmp_path / "ledger.db")
        runner.stop_current = AsyncMock(return_value="active-run")
        async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as session:
            bot = telegram_bot.TelegramBot(TelegramAPI(TOKEN, session), CHAT_ID, runner)
            task = asyncio.create_task(bot.poll())
            await asyncio.wait_for(waiting.wait(), 2)
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        runner.stop_current.assert_awaited_once()
        assert offsets == [0, 9]
        assert [item["text"] for item in sent] == [
            "Stopped run active-run.", "No recurring bills recorded yet.",
        ]
        assert all(item["chat_id"] == CHAT_ID for item in sent)

    asyncio.run(scenario())


def test_pdf_download_uses_get_file_and_checks_signature(tmp_path):
    async def scenario():
        calls = []

        def telegram(request):
            calls.append(request.url.path)
            if request.url.path.endswith("/getFile"):
                assert json.loads(request.content) == {"file_id": "fixture-file"}
                return accepted({"file_path": "documents/test.pdf"})
            return httpx.Response(200, content=b"%PDF-1.7\nsample PDF")

        target = tmp_path / "invoice.pdf"
        async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as session:
            await TelegramAPI(TOKEN, session).download_pdf("fixture-file", target)
        assert calls == [f"/bot{TOKEN}/getFile", f"/file/bot{TOKEN}/documents/test.pdf"]
        assert target.read_bytes().startswith(b"%PDF-")

        async def invalid(request):
            return accepted({"file_path": "../unexpected"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(invalid)) as session:
            with pytest.raises(TelegramError, match="invalid download path"):
                await TelegramAPI(TOKEN, session).download_pdf("fixture-file", target)

    asyncio.run(scenario())


def test_text_runs_real_pipeline_and_replies_with_calendar(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", " ")
    monkeypatch.setenv("BILLGUARD_VENDOR_CONTACTS", "{}")

    async def scenario():
        requests = []
        runner = RunSupervisor(
            db=tmp_path / "ledger.db", traces=tmp_path / "traces",
            reminders=tmp_path / "reminders", kill_flag=tmp_path / "kill.flag",
        )

        def telegram(request):
            requests.append((request.url.path.rsplit("/", 1)[-1], request.content))
            return accepted({})

        text = (
            "Vendor: Example Utility\nBilling Cycle: Monthly\nTotal Due: INR 100\n"
            "Renewal Date: 2026-12-03\n"
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as session:
            bot = telegram_bot.TelegramBot(TelegramAPI(TOKEN, session), CHAT_ID, runner)
            await bot.handle(private_message(text=text))
            await asyncio.wait_for(bot.delivery, 5)
            await bot.handle(private_message(text="/status"))

        assert [method for method, _ in requests] == ["sendMessage", "sendDocument", "sendMessage"]
        report = json.loads(requests[0][1])["text"]
        assert "Example Utility" in report and "INR 100.00" in report
        assert b"TRIGGER:-PT48H" in requests[1][1]
        assert "1,200.00/year" in json.loads(requests[2][1])["text"]
        assert read_burn(runner.db)["INR"]["monthly"] == 100
        assert "Telegram reply delivered" in runner.current.trace.path.read_text(encoding="utf-8")

    asyncio.run(scenario())


def test_summary_includes_pricing_block_and_reminder():
    events = [
        {"state": "FIREWALL_SCAN", "security_warnings": ["Matched injection pattern"]},
        {"state": "FIND_CHEAPER_PLANS", "detail": "Vendor INR 500\nAlerts: PRICE_HIKE\nhttps://plan.example",
         "pricing_sources": ["ddgs"]},
        {"state": "POLICY_CHECK", "policy_verdict": "BLOCK", "rule_triggered": "UNKNOWN_VENDOR_REVIEW"},
        {"state": "EXECUTE_ACTIONS", "reminder_path": "saved.ics"},
    ]
    report, reminder = telegram_bot._result(events, 0)
    assert all(term in report for term in ("https://plan.example", "PRICE_HIKE", "REDACTED",
                                             "BLOCK: UNKNOWN_VENDOR_REVIEW"))
    assert reminder == "saved.ics"


def test_lifespan_starts_and_cancels_configured_polling(monkeypatch):
    monkeypatch.setattr(monitor, "load_dotenv", lambda: None)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(CHAT_ID))
    called = []

    async def poll(self):
        called.append(self.chat_id)
        try:
            await asyncio.Event().wait()
        finally:
            called.append("stopped")

    monkeypatch.setattr(telegram_bot.TelegramBot, "poll", poll)
    with TestClient(monitor.create_app(), base_url="http://localhost") as client:
        assert client.get("/").status_code == 200
    assert called == [CHAT_ID, "stopped"]

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", " ")
    with TestClient(monitor.create_app(), base_url="http://localhost") as client:
        assert client.get("/").status_code == 200
    assert called == [CHAT_ID, "stopped"]


def test_forwarded_pdf_worker_downloads_then_processes(tmp_path, monkeypatch):
    sample = Path(__file__).with_name("fixtures") / "test_ott_trial_trap_bill.pdf"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("LLM_API_KEY", " ")
    monkeypatch.setenv("BILLGUARD_VENDOR_CONTACTS", "{}")
    monkeypatch.setattr(agent, "find_cheaper_plans", lambda *args: [])
    calls = []

    def telegram(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/getFile"):
            assert json.loads(request.content)["file_id"] == "forwarded"
            return accepted({"file_path": "documents/notice.pdf"})
        return httpx.Response(200, content=sample.read_bytes())

    monkeypatch.setattr(telegram_api, "client",
                        lambda: httpx.AsyncClient(transport=httpx.MockTransport(telegram)))
    worker_main(json.dumps({
        "path": str(tmp_path / "forwarded.pdf"), "db": str(tmp_path / "ledger.db"),
        "trace_dir": str(tmp_path / "traces"), "reminder_dir": str(tmp_path / "reminders"),
        "kill_flag": str(tmp_path / "kill.flag"), "run_id": "pdf-telegram",
        "telegram_file_id": "forwarded", "notify_webhook": False,
    }))
    assert calls == [f"/bot{TOKEN}/getFile", f"/file/bot{TOKEN}/documents/notice.pdf"]
    trace = (tmp_path / "traces" / "run_pdf-telegram.jsonl").read_text(encoding="utf-8")
    assert "MALICIOUS_BILL_CONTENT" in trace and "EXTRACT_BILL_JSON" not in trace
    assert not list((tmp_path / "reminders").glob("*.ics"))


def test_unknown_vendor_reply_and_authorized_callback(tmp_path, monkeypatch):
    from src.audit import Trace
    from src.ledger import Ledger
    from src.local_extraction import extract_local
    from src.reports import build_report, save_report
    from src.schemas import RawEmail
    from src.supervisor import Run

    monkeypatch.setenv("BILLGUARD_VENDOR_CONTACTS", "{}")

    async def scenario():
        calls = []
        runner = RunSupervisor(db=tmp_path / "history.db", traces=tmp_path / "traces")
        ledger = Ledger(runner.db)
        vendor = "Unknown Fiber Company " + "X" * 72
        bill = extract_local(f"Vendor: {vendor}\nTotal Due: INR 100")
        email = RawEmail(message_id="fixture", subject="", body="", sender="")
        ledger.record_bill(email, bill)
        trace = Trace(runner.traces)
        trace.append("COMPLETE")
        save_report(runner.db, email.message_id, trace.run_id,
                    build_report(bill, [], None, [], trace.path, is_unknown_vendor=True))
        task = asyncio.get_running_loop().create_future()
        task.set_result(0)

        def respond(request):
            method = request.url.path.rsplit("/", 1)[-1]
            calls.append((method, json.loads(request.content)))
            return accepted({})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as session:
            bot = telegram_bot.TelegramBot(TelegramAPI(TOKEN, session), CHAT_ID, runner)
            await bot._deliver(Run(trace, task=task))
            method, payload = calls[-1]
            assert method == "sendMessage" and "is unknown" in payload["text"]
            button = payload["reply_markup"]["inline_keyboard"][0][0]
            assert button["text"] == "Add to Allowlist"
            data = button["callback_data"]
            assert len(data.encode()) <= 64 and vendor not in data
            query = {"id": "button-1", "message": private_message(), "data": data}
            await bot.allowlist.handle({**query, "from": {"id": 99}}, bot._reply)
            assert not ledger.is_vendor_allowed(vendor)
            await bot.allowlist.handle({**query, "from": {"id": CHAT_ID}}, bot._reply)
            assert ledger.is_vendor_allowed(vendor)
            assert calls[-2] == ("answerCallbackQuery", {"callback_query_id": "button-1"})
            assert calls[-1][1]["text"] == f"Added {vendor} to your trusted allowlist."
            await bot.allowlist.handle({**query, "from": {"id": CHAT_ID}}, bot._reply)
            assert calls[-1][1]["text"] == "This button has expired."

    asyncio.run(scenario())
