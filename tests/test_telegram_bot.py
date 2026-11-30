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
UTILITY = [
    {"text": "Scan Inbox", "callback_data": "action:scan"},
    {"text": "Status", "callback_data": "action:status"},
    {"text": "Kill Switch", "callback_data": "action:kill"},
]


def accepted(payload):
    return httpx.Response(200, json={"ok": True, "result": payload})


def private_message(**fields):
    return {"chat": {"type": "private", "id": CHAT_ID}, **fields}


@pytest.mark.parametrize("kind", ["normal", "trial", "trap", "failed"])
def test_every_report_delivered_to_telegram_has_utility_controls(tmp_path, kind):
    from src.audit import Trace
    from src.ledger import Ledger
    from src.reports import build_report, save_report
    from src.schemas import BillRecord
    from src.supervisor import Run

    async def scenario():
        runner = RunSupervisor(db=tmp_path / "ledger.db", traces=tmp_path / "traces")
        ledger, trace = Ledger(runner.db), Trace(runner.traces)
        if kind == "failed":
            trace.append("FAILED", "Fixture worker failed", blocked_stage="INGEST")
        else:
            outcome = ({"status": "BLOCKED", "blocked_stage": "FIREWALL_SCAN",
                        "blocked_reason": "MALICIOUS_BILL_CONTENT"} if kind == "trap" else {})
            bill = BillRecord(vendor="Fixture", amount=100, is_free_trial=kind == "trial")
            save_report(ledger.path, kind, trace.run_id, build_report(bill, [], None, [], trace.path, **outcome))
        task = asyncio.get_running_loop().create_future()
        task.set_result(int(kind == "failed"))
        sent = []

        def respond(request):
            sent.append(json.loads(request.content))
            return accepted({})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as session:
            await telegram_bot.TelegramBot(TelegramAPI(TOKEN, session), CHAT_ID, runner)._deliver(Run(trace, task=task))
        [message] = sent
        assert message["reply_markup"] == {"inline_keyboard": [UTILITY]}
        assert {"normal": "Bill Logged", "trial": "Free Trial Expiring", "trap": "Trap Blocked",
                "failed": "Run Failed"}[kind] in message["text"]

    asyncio.run(scenario())


def test_split_report_retains_working_approvals_and_controls_on_each_message(tmp_path):
    from src.audit import Trace
    from src.reports import build_report
    from src.telegram_report import render_report, report_keyboard

    trace = Trace(tmp_path)
    report = build_report(None, [], None, [], trace.path, status="FAILED", blocked_stage="INGEST",
                          blocked_reason="Unreadable input. " * 400).model_dump(mode="json")
    report.update(approval_id=7, approval_type="gmail_draft")
    parts = list(telegram_api.report_payloads(CHAT_ID, render_report(report), report_keyboard(report)))
    assert len(parts) > 1
    for part in parts:
        assert len(part["text"]) <= 4096
        assert part["text"].endswith(f"• Trace: <code>{trace.path.name}</code>")
        actions, utility = part["reply_markup"]["inline_keyboard"]
        assert [b["callback_data"] for b in actions] == ["approve:7", "dismiss:7"]
        assert utility == UTILITY


def test_poll_acknowledges_utility_buttons_and_runs_only_authorized_commands(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIL_MODE", "mock")

    async def scenario():
        runner = RunSupervisor(db=tmp_path / "ledger.db", traces=tmp_path / "traces", kill_flag=tmp_path / "kill.flag")
        runner.mail_source = "mock"
        log, offsets = [], []
        finished = asyncio.Event()

        def callback(action, actor=CHAT_ID, chat_id=CHAT_ID, chat_type="private"):
            return {"from": {"id": actor}, "message": {"chat": {"id": chat_id, "type": chat_type}},
                    "data": "action:" + action}

        updates = [callback("kill", actor=99), callback("scan", chat_id=99), callback("status", chat_type="group"),
                   callback("scan"), callback("scan"), callback("status"), callback("kill"), callback("scan"),
                   callback("obsolete")]

        async def telegram(request):
            method = request.url.path.rsplit("/", 1)[-1]
            data = json.loads(request.content)
            if method == "getUpdates":
                offsets.append(data["offset"])
                if len(offsets) == 1:
                    return accepted([{"update_id": i, "callback_query": {**q, "id": str(i)}}
                                     for i, q in enumerate(updates, 1)])
                finished.set()
                await asyncio.Event().wait()
            log.append((method, data, runner.current is not None, runner.paused))
            return accepted({})

        async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as session:
            bot = telegram_bot.TelegramBot(TelegramAPI(TOKEN, session), CHAT_ID, runner)
            task = asyncio.create_task(bot.poll())
            try:
                await asyncio.wait_for(finished.wait(), 10)
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                await runner.stop_current()
        assert offsets == [0, 10]
        acks = [(data["callback_query_id"], has_run, paused) for method, data, has_run, paused in log
                if method == "answerCallbackQuery"]
        assert [i for i, _, _ in acks] == list(map(str, range(1, 10)))
        assert acks[3] == ("4", False, False) and acks[6] == ("7", True, False)
        replies = [data for method, data, _, _ in log if method == "sendMessage"]
        assert len(replies) == 6 and all(reply["chat_id"] == CHAT_ID for reply in replies)
        scan, busy, status, killed, paused, unknown = [reply["text"] for reply in replies]
        assert runner.current.trace.run_id in scan and "active" in busy.lower()
        assert "RUNNING" in status and "paused" in killed.lower() and "/resume" in paused
        assert runner.paused and unknown

    asyncio.run(scenario())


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
                assert set(payload["allowed_updates"]) == {"message", "callback_query"}
                if len(offsets) > 1:
                    waiting.set()
                    await asyncio.Event().wait()
                return accepted([
                    {"update_id": 5, "message": {"chat": {"type": "private", "id": 99}, "text": "/kill"}},
                    {"update_id": 6, "message": {"chat": {"type": "group", "id": CHAT_ID}, "text": "/kill"}},
                    {"update_id": 7, "message": private_message(text="/kill@BillGateBot")},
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
        assert "Stopped run active-run" in sent[0]["text"]
        assert "READY" in sent[1]["text"] and "No recurring bills recorded yet." in sent[1]["text"]
        assert all(item["chat_id"] == CHAT_ID for item in sent)

    asyncio.run(scenario())


def test_kill_callback_is_acknowledged_while_a_draft_approval_is_in_flight(tmp_path, monkeypatch):
    from src import telegram_approvals

    async def scenario():
        runner = RunSupervisor(db=tmp_path / "ledger.db", kill_flag=tmp_path / "kill.flag")
        resolving, confirmed, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        acks = []

        async def slow_resolve(*args, **kwargs):
            resolving.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        monkeypatch.setattr(telegram_approvals, "_resolve", slow_resolve)
        def update(i, data):
            return {"update_id": i, "callback_query": {"id": str(i), "from": {"id": CHAT_ID},
                    "message": private_message(), "data": data}}

        async def telegram(request):
            data = json.loads(request.content)
            method = request.url.path.rsplit("/", 1)[-1]
            if method == "getUpdates":
                if data["offset"] == 0:
                    return accepted([update(1, "draft:approve:1:old_run")])
                if data["offset"] == 2:
                    await resolving.wait()
                    return accepted([update(2, "action:kill")])
                await asyncio.Event().wait()
            if method == "answerCallbackQuery":
                acks.append(data["callback_query_id"])
            elif method == "sendMessage" and "paused" in data["text"].lower():
                confirmed.set()
            return accepted({})

        async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as session:
            task = asyncio.create_task(telegram_bot.TelegramBot(TelegramAPI(TOKEN, session), CHAT_ID, runner).poll())
            try:
                await asyncio.wait_for(confirmed.wait(), 2)
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        assert acks == ["1", "2"] and runner.paused and cancelled.is_set()

    asyncio.run(scenario())


def test_approved_imap_draft_keeps_its_link_in_subsequent_reports(tmp_path, monkeypatch):
    from src import preferences, watcher
    from src.audit import Trace
    from src.ledger import Ledger
    from src.reports import build_report, reports_for_run, save_report
    from src.schemas import BillRecord
    from src.telegram_report import report_keyboard

    ledger, trace = Ledger(tmp_path / "ledger.db"), Trace(tmp_path / "traces")
    ledger.preferences.hold(trace.run_id, "message", "Vendor", "gmail_draft", "Review",
                            recipient="billing@example.org", draft_body="Please review the rate.")
    save_report(ledger.path, "message", trace.run_id, build_report(BillRecord(vendor="Vendor", amount=15),
                                                                   [], None, [], trace.path))
    monkeypatch.setattr(watcher, "mail_mode", lambda: "gmail")
    monkeypatch.setattr(watcher, "imap_configured", lambda: True)
    monkeypatch.setattr(preferences, "save_gmail_draft", lambda *args, **kwargs: True)
    [approval] = ledger.preferences.pending()
    result = ledger.preferences.resolve(approval["id"], True, tmp_path / "drafts", tmp_path / "traces")
    assert result["gmail_draft_appended"]
    [report] = reports_for_run(ledger.path, trace.run_id)
    assert report_keyboard(report)["inline_keyboard"] == [[telegram_api.GMAIL_DRAFTS_BUTTON], UTILITY]


def test_missing_authorized_chat_cannot_trigger_commands(tmp_path):
    async def scenario():
        runner = RunSupervisor(db=tmp_path / "ledger.db", kill_flag=tmp_path / "kill.flag")
        api = AsyncMock()
        bot = telegram_bot.TelegramBot(api, None, runner)
        await bot.handle(private_message(text="/scan"))
        await bot.handle_callback({"id": "query", "from": {"id": CHAT_ID}, "message": private_message(),
                                   "data": "action:kill"})
        assert runner.current is None and not runner.paused
        api.call.assert_awaited_once_with("answerCallbackQuery", data={"callback_query_id": "query"})

    asyncio.run(scenario())


def test_review_only_approval_resolves_the_recorded_review(tmp_path):
    from src.audit import Trace
    from src.ledger import Ledger
    from src.reports import build_report, reports_for_run, save_report
    from src.telegram_report import report_keyboard

    runner = RunSupervisor(db=tmp_path / "ledger.db", traces=tmp_path / "traces", kill_flag=tmp_path / "kill.flag")
    ledger, trace = Ledger(runner.db), Trace(runner.traces)
    ledger.preferences.hold(trace.run_id, "bill", "Vendor", "review_bill", "Verify the billing total.")
    save_report(ledger.path, "bill", trace.run_id, build_report(None, [], None, [], trace.path, status="BLOCKED"))
    [report] = reports_for_run(ledger.path, trace.run_id)
    [row, utility] = report_keyboard(report)["inline_keyboard"]
    assert [button["text"] for button in row] == ["✅ Approve Review", "❌ Dismiss"] and utility == UTILITY
    bot = telegram_bot.TelegramBot(AsyncMock(), CHAT_ID, runner)
    message = private_message(text=f"• Trace: {trace.path.name}", message_id=55)
    asyncio.run(bot.handle_callback({"id": "review", "data": row[0]["callback_data"],
                                     "message": message, "from": {"id": CHAT_ID}}))
    assert not ledger.preferences.pending()
    edit = bot.api.call.await_args
    assert edit.args == ("editMessageText",)
    assert "Review approved" in edit.kwargs["data"]["text"]
    assert edit.kwargs["data"]["reply_markup"] == {"inline_keyboard": [UTILITY]}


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


def test_text_runs_real_pipeline_and_replies_with_calendar(tmp_path, monkeypatch, no_live_plan_results):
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
            await asyncio.wait_for(bot.delivery, 15)
            await bot.handle(private_message(text="/status"))

        assert [method for method, _ in requests] == ["sendMessage", "sendDocument", "sendMessage"]
        payload = json.loads(requests[0][1])
        assert payload["parse_mode"] == "HTML"
        report = payload["text"]
        assert "Example Utility" in report and "INR 100.00" in report
        assert b"TRIGGER:-PT48H" in requests[1][1]
        assert "1,200.00/year" in json.loads(requests[2][1])["text"]
        assert read_burn(runner.db)["INR"]["monthly"] == 100
        assert "Telegram reply delivered" in runner.current.trace.path.read_text(encoding="utf-8")

    asyncio.run(scenario())


@pytest.mark.parametrize("chat", [CHAT_ID, None])
def test_lifespan_starts_and_cancels_configured_polling(monkeypatch, chat):
    monkeypatch.setattr(monitor, "load_dotenv", lambda: None)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(chat) if chat else "")
    monkeypatch.setenv("TELEGRAM_ENABLED", "false")  # Outbound notifications can be off.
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
    assert called == [chat, "stopped"]

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", " ")
    with TestClient(monitor.create_app(), base_url="http://localhost") as client:
        assert client.get("/").status_code == 200
    assert called == [chat, "stopped"]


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
            await bot.handle_callback({**query, "from": {"id": 99}})
            assert not ledger.is_vendor_allowed(vendor)
            await bot.handle_callback({**query, "from": {"id": CHAT_ID}})
            assert ledger.is_vendor_allowed(vendor)
            assert calls[-2] == ("answerCallbackQuery", {"callback_query_id": "button-1"})
            assert calls[-1][1]["text"] == f"Added {vendor} to your trusted allowlist."
            await bot.handle_callback({**query, "from": {"id": CHAT_ID}})
            assert calls[-1][1]["text"] == "This button has expired."

    asyncio.run(scenario())


@pytest.mark.parametrize(("pending", "calendar", "draft"), [
    (True, False, False), (False, True, True), (True, True, True),
])
def test_report_send_message_includes_available_inline_actions(tmp_path, pending, calendar, draft):
    from src.audit import Trace
    from src.ledger import Ledger
    from src.reports import build_report, save_report
    from src.schemas import BillRecord
    from src.supervisor import Run

    async def scenario():
        runner = RunSupervisor(db=tmp_path / "ledger.db", traces=tmp_path / "traces",
                               kill_flag=tmp_path / "kill.flag")
        ledger = Ledger(runner.db)
        trace = Trace(runner.traces)
        url = "https://www.google.com/calendar/event?eid=fixture"
        events = []
        if calendar:
            events.append({"state": "google_calendar_event_created", "google_event_id": "event",
                           "google_calendar_url": url})
        if draft:
            events.append({"state": "gmail_draft_created", "gmail_draft_id": "fixture-draft"})
        report = build_report(BillRecord(vendor="Example", amount=80), [], None, events, trace.path)
        if pending:
            ledger.preferences.hold(trace.run_id, "bill", "Example", "gmail_draft", "Review",
                                    recipient="billing@example.org", draft_body="Please review the charge.")
        save_report(ledger.path, "bill", trace.run_id, report)
        task = asyncio.get_running_loop().create_future()
        task.set_result(0)
        requests = []

        def respond(request):
            requests.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
            return accepted({})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as session:
            bot = telegram_bot.TelegramBot(TelegramAPI(TOKEN, session), CHAT_ID, runner)
            await bot._deliver(Run(trace, task=task))
        [(method, payload)] = requests
        assert method == "sendMessage" and payload["parse_mode"] == "HTML"
        buttons = [button for row in payload["reply_markup"]["inline_keyboard"] for button in row]
        assert payload["reply_markup"]["inline_keyboard"][-1] == UTILITY
        if pending:
            approval, = ledger.preferences.pending()
            assert {button.get("callback_data") for button in buttons} >= {
                f'approve:{approval["id"]}', f'dismiss:{approval["id"]}',
            }
        if calendar:
            assert {"text": "Open Calendar", "url": report.actions_taken.google_calendar_url} in buttons
        if draft:
            assert {"text": "✉️ Open Gmail Drafts", "url": "https://mail.google.com/mail/u/0/#drafts"} in buttons

    asyncio.run(scenario())


@pytest.mark.parametrize("action", ["approve", "dismiss"])
def test_approval_callback_edits_report_and_only_creates_unsent_draft(tmp_path, monkeypatch, action):
    from unittest.mock import Mock

    from src import google_sync, telegram_approvals, watcher
    from src.audit import Trace
    from src.ledger import Ledger
    from src.reports import build_report, save_report
    from src.schemas import BillRecord

    runner = RunSupervisor(db=tmp_path / "ledger.db", traces=tmp_path / "traces", kill_flag=tmp_path / "kill.flag")
    runner.approval_drafts = tmp_path / "drafts"
    ledger = Ledger(runner.db)
    ledger.add_allowed_vendor("Example", "billing@example.org")
    original, report_trace = Trace(runner.traces), Trace(runner.traces)
    ledger.preferences.hold(original.run_id, "bill", "Example", "gmail_draft", "Review",
                            recipient="billing@example.org", draft_body="Please check the rate.")
    approval, = ledger.preferences.pending()
    identifier = approval["id"]
    save_report(ledger.path, "bill", report_trace.run_id,
                build_report(BillRecord(vendor="Example", amount=80), [], None, [], report_trace.path))
    google = Mock()
    google.execute.return_value = {"id": "created-draft"}
    monkeypatch.setattr(watcher, "mail_mode", lambda: "real")
    monkeypatch.setattr(google_sync, "google_connected", lambda: True)
    monkeypatch.setattr(google_sync, "GoogleClient", Mock(return_value=google))

    async def resolve(runner, db, identifier, approve, drafts, *, expected_run_id):
        assert expected_run_id == original.run_id
        return ledger.preferences.resolve(identifier, approve, drafts, runner.traces,
                                          kill_flag=runner.kill_flag, expected_run_id=expected_run_id)

    monkeypatch.setattr(telegram_approvals, "resolve_approval", resolve)

    async def scenario():
        calls = []

        def respond(request):
            calls.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
            return accepted({})

        original_text = f"BillGate report\n\n• Trace: {report_trace.path.name}"
        calendar = {"text": "Open Calendar", "url": "https://calendar.google.com/calendar/"}
        markup = {"inline_keyboard": [[{"text": action, "callback_data": f"{action}:{identifier}"}], [calendar]]}
        message = private_message(message_id=71, text=original_text, reply_markup=markup)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as session:
            bot = telegram_bot.TelegramBot(TelegramAPI(TOKEN, session), CHAT_ID, runner)
            query = {"id": "fixture-callback", "message": message, "data": f"{action}:{identifier}"}
            await bot.handle_callback({**query, "from": {"id": 99}})
            assert [method for method, _ in calls] == ["answerCallbackQuery"]
            calls.clear()
            await bot.handle_callback({**query, "from": {"id": CHAT_ID}})
        assert [method for method, _ in calls] == ["answerCallbackQuery", "editMessageText"]
        updated = calls[-1][1]
        assert updated["message_id"] == 71 and updated["text"].startswith(original_text)
        links = updated["reply_markup"]["inline_keyboard"]
        assert links[0] == [calendar]
        assert links[-1] == UTILITY
        assert all("callback_data" not in button for row in links[:-1] for button in row)
        if action == "approve":
            google.service.users().drafts().create.assert_called_once()
            assert "Gmail draft created" in updated["text"]
            assert links[-2][0]["url"].endswith("#drafts")
        else:
            google.service.users().drafts().create.assert_not_called()
            assert "dismissed" in updated["text"]
        google.service.users().drafts().send.assert_not_called()
        google.service.users().messages().send.assert_not_called()
        assert not ledger.preferences.pending()

    asyncio.run(scenario())
