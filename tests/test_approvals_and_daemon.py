"""Verify hands-free intake, user rules, and manual approval decisions."""

import asyncio
import json
import os
import socket
from email import policy
from email.parser import BytesParser
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from src.audit import Trace, last_event
from src.daemon import BillDaemon
from src.ledger import Ledger
from src.monitor import create_app
from src.preferences import BudgetRules
from src.schemas import BillRecord, RawEmail
from src.supervisor import RunSupervisor


@pytest.fixture
def runner(tmp_path, monkeypatch):
    for key in ("LLM_API_KEY", "TELEGRAM_BOT_TOKEN", "DISCORD_WEBHOOK_URL", "IMAP_HOST", "IMAP_USER"):
        monkeypatch.setenv(key, " ")
    monkeypatch.setenv("BILLGUARD_VENDOR_CONTACTS", "{}")
    return RunSupervisor(
        db=tmp_path / "history.db", traces=tmp_path / "traces",
        reminders=tmp_path / "reminders", kill_flag=tmp_path / "kill.flag",
    )


def test_review_approve_exports_eml_and_reject_is_audited(runner, tmp_path):
    ledger = Ledger(runner.db)
    trace = Trace(runner.traces)
    trace.append("COMPLETE", tokens_used=45)
    ledger.preferences.hold(
        trace.run_id, "draft-bill", "Utility", "gmail_draft", "Review a hike",
        recipient="billing@example.invalid", draft_body="Please review my invoice.",
    )
    ledger.preferences.hold(trace.run_id, "unknown-bill", "Unknown", "unknown_vendor", "Review vendor")
    with TestClient(create_app(runner, drafts=tmp_path / "drafts"), base_url="http://localhost") as client:
        assert "Pending Approvals" in client.get("/").text
        draft, unknown = client.get("/controls").json()["pending"]
        url = f"/approvals/{draft['id']}/approve"
        assert client.post(url, headers={"Origin": "https://elsewhere.example"}).status_code == 403
        approved = client.post(url).json()
        assert approved["status"] == "APPROVED"
        export = tmp_path / "drafts" / approved["draft"]
        message = BytesParser(policy=policy.default).parsebytes(export.read_bytes())
        assert message["To"] == "billing@example.invalid"
        assert message.get_content().strip() == "Please review my invoice."
        assert last_event(trace.path)["state"] == "HUMAN_APPROVED"
        assert last_event(trace.path)["tokens_used"] == 45
        assert client.post(url).status_code == 409
        assert client.post(f"/approvals/{unknown['id']}/reject").json()["status"] == "REJECTED"
        assert last_event(trace.path)["state"] == "HUMAN_REJECTED"
        assert client.get("/controls").json()["pending"] == []
    assert list((tmp_path / "drafts").glob("*.eml")) == [export]


def test_rules_change_alerts_and_savings_are_grouped_by_currency(runner):
    with TestClient(create_app(runner), base_url="http://localhost") as client:
        assert client.get("/controls").json()["rules"] == BudgetRules().model_dump()
        assert client.post("/rules", json={"hike_alert_pct": -5}).status_code == 422
        assert client.post("/rules", json={
            "monthly_budget_cap": 120, "hike_alert_pct": 25,
            "trial_alert_days": 2, "min_annual_savings": 2000,
        }).status_code == 200
        ledger = Ledger(runner.db)
        assert ledger.preferences.rules().hike_alert_pct == 25
        for message_id, amount in (("first", 100), ("second", 120), ("third", 151)):
            bill = BillRecord(vendor="Utility", amount=amount)
            email = RawEmail(message_id=message_id, sender="", subject="", body="")
            flags = ledger.record_bill(email, bill)
            assert flags == (["PRICE_HIKE"] if message_id == "third" else [])
            ledger.preferences.record_savings(message_id, amount * 20)
        assert client.get("/controls").json()["savings"] == {"INR": 3020}


def _old_file(path: Path, text: str):
    path.write_text(text, encoding="utf-8")
    os.utime(path, (100, 100))


@pytest.mark.parametrize("unavailable_folder", [False, True], ids=["factory", "unavailable-drop-folder"])
def test_factory_picks_up_new_real_gmail_bill_without_manual_run(tmp_path, monkeypatch, unavailable_folder):
    from src import daemon, monitor, supervisor

    monkeypatch.setenv("MAIL_MODE", "real")
    monkeypatch.setattr(daemon, "google_connected", lambda: True)
    monkeypatch.setattr(monitor, "BillDaemon", partial(BillDaemon, interval=.2))
    # Substitute the Gmail mailbox in the child process, keeping the real worker and ledger.
    fake_gmail = """
from pathlib import Path
from src import google_auth, google_sync
from src.watcher import parse_mailbox_email
google_auth.google_connected = lambda: True
def unread(*, is_processed, **kwargs):
    message = Path("simulated-gmail.eml")
    if not message.exists() or is_processed("google:fixture"):
        return []
    return [parse_mailbox_email(message.read_bytes()).model_copy(update={"message_id": "google:fixture"})]
google_sync.fetch_unread_bill_emails = unread
"""
    monkeypatch.setattr(supervisor, "_BOOTSTRAP", supervisor._BOOTSTRAP.replace(
        "from src.supervisor import worker_main", fake_gmail + "from src.supervisor import worker_main"))

    def wait_for(check, message):
        deadline = monotonic() + 8
        while monotonic() < deadline:
            if check():
                return
            sleep(.05)
        pytest.fail(message)

    if unavailable_folder:
        folder = tmp_path / "incoming"
        folder.write_text("This path is a file.")
        app = create_app(incoming=folder)
    else:
        app = create_app()
    with TestClient(app, base_url="http://localhost") as client:
        wait_for(lambda: any(last_event(path).get("state") == "COMPLETE" for path in Path("traces").glob("run_*.jsonl")),
                 "The factory never completed its first automatic Gmail poll")
        assert client.get("/status").json()["run_id"] is None  # An empty poll stays out of the dashboard.
        (tmp_path / "simulated-gmail.eml").write_bytes(
            b"Subject: Monthly invoice\r\n\r\nVendor: Fixture Fiber\r\nTotal Due: INR 499\r\n")
        wait_for(lambda: client.get("/status").json()["run_id"], "The next Gmail poll did not publish the new bill")
        assert "event: run_end" in client.get("/events").text
        [report] = client.get("/reports").json()
        assert (report["id"], report["status"], report["bill"]["amount"]) == ("google:fixture", "COMPLETED", 499)


def test_daemon_archives_bill_and_queues_unknown_vendor(runner, tmp_path):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    pending = incoming / "bill.eml"
    _old_file(pending, "Subject: Example\n\nVendor: Unlisted Utility\nTotal Due: INR 100\n")
    Ledger(runner.db).preferences.save_rules(BudgetRules(monthly_budget_cap=50))
    archive = incoming / "processed" / pending.name
    with TestClient(create_app(runner, incoming=incoming), base_url="http://localhost") as client:
        deadline = monotonic() + 12
        while not archive.exists() and monotonic() < deadline:
            sleep(.05)
        assert not pending.exists()
        assert archive.is_file()
        assert client.get("/status").json()["burn"]["INR"]["monthly"] == 100
        item, = client.get("/controls").json()["pending"]
        assert item["action_type"] == "unknown_vendor"
        assert "MONTHLY_BUDGET_EXCEEDED" in client.get("/events").text
        assert last_event(runner.current.trace.path)["state"] == "COMPLETE"

def test_daemon_preserves_invalid_files_and_respects_kill_flag(runner, tmp_path):
    async def scenario():
        incoming = tmp_path / "incoming"
        incoming.mkdir()
        pending = incoming / "bill.eml"
        _old_file(pending, "Subject: Invalid bill\n\nNo structured invoice here.")
        daemon = BillDaemon(runner, incoming)
        runner.kill_flag.touch()
        await daemon.tick()
        assert runner.current is None
        runner.kill_flag.unlink()
        await daemon.tick()
        assert pending.exists() and last_event(runner.current.trace.path)["state"] == "FAILED"
        prior = runner.current
        await daemon.tick()
        assert runner.current is prior

    asyncio.run(scenario())


def test_kill_interrupts_daemon_imap_and_pauses_scheduled_intake(runner, tmp_path, monkeypatch):
    async def scenario():
        with socket.create_server(("127.0.0.1", 0)) as listener:
            listener.setblocking(False)
            monkeypatch.setenv("IMAP_HOST", "127.0.0.1")
            monkeypatch.setenv("IMAP_PORT", str(listener.getsockname()[1]))
            monkeypatch.setenv("IMAP_USER", "fixture")
            monkeypatch.setenv("IMAP_APP_PASSWORD", "fixture")
            daemon = BillDaemon(runner, tmp_path)
            tick = asyncio.create_task(daemon.tick())
            connection, _ = await asyncio.wait_for(asyncio.get_running_loop().sock_accept(listener), 5)
            with connection:
                started = monotonic()
                stopped = await runner.stop_current(pause=True)
                assert stopped == runner.current.trace.run_id and monotonic() - started < 1
            await tick
            prior = runner.current
            await daemon.tick()
            assert daemon.paused() and runner.current is prior
            assert last_event(prior.trace.path)["event"] == "KILLED_BY_USER"

    asyncio.run(scenario())


def test_manual_scan_can_join_only_the_selected_mailbox_poll(runner, monkeypatch):
    async def scenario():
        done = asyncio.Event()

        async def worker(*args):
            await done.wait()
            return 0

        monkeypatch.setattr(runner, "_run", worker)
        runner.mail_source = "real"
        poll = runner.start(background_poll=True)
        try:
            runner.mail_source = "mock"
            with pytest.raises(RuntimeError, match="already active"):
                runner.scan_inbox()
            assert runner.visible is None
            runner.mail_source = "real"
            assert runner.scan_inbox() is poll and runner.visible is poll
            with pytest.raises(RuntimeError, match="already active"):
                runner.scan_inbox()
        finally:
            done.set()
            await poll.task

    asyncio.run(scenario())


@pytest.mark.parametrize(("user", "password"), [
    ("", "fixture"), ("valid@example.org", " "),
    ("your_dedicated_agent_inbox@gmail.com", "fixture"),
    ("valid@example.org", "xxxx_xxxx_xxxx_xxxx"),
])
def test_daemon_skips_placeholder_imap(runner, tmp_path, monkeypatch, user, password):
    monkeypatch.setenv("IMAP_HOST", "imap.example.org")
    monkeypatch.setenv("IMAP_USER", user)
    monkeypatch.setenv("IMAP_APP_PASSWORD", password)
    asyncio.run(BillDaemon(runner, tmp_path).tick())
    assert runner.current is None


@pytest.mark.parametrize(("status", "states", "published"), [
    (0, ["INGEST", "COMPLETE"], False),
    (1, ["INGEST", "FAILED"], False),
    (0, ["INGEST", "DEDUPLICATE", "SKIPPED_NON_BILL", "COMPLETE"], False),
    (0, ["INGEST", "DEDUPLICATE", "LEDGER_ANOMALY_CHECK", "COMPLETE"], True),
])
def test_background_imap_publishes_only_when_it_finds_a_bill(
    runner, tmp_path, monkeypatch, caplog, status, states, published,
):
    monkeypatch.setenv("IMAP_HOST", "imap.example.org")
    monkeypatch.setenv("IMAP_USER", "valid@example.org")
    monkeypatch.setenv("IMAP_APP_PASSWORD", "fixture")

    def worker(argv, **kwargs):
        arguments = json.loads(argv[-1])
        trace = Trace(runner.traces, arguments["run_id"])
        for state in states:
            data = {"bill": {"vendor": "Fixture"}} if state == "LEDGER_ANOMALY_CHECK" else {}
            trace.append(state, **data)
        return SimpleNamespace(poll=lambda: status, returncode=status)

    monkeypatch.setattr("src.supervisor.subprocess.Popen", worker)

    async def scenario():
        prior = runner.start()
        await prior.task
        await BillDaemon(runner, tmp_path).tick()
        assert runner.visible is (runner.current if published else prior)

    asyncio.run(scenario())
    assert ("Background IMAP poll failed" in caplog.text) == (status == 1)


def test_recent_bills_survive_dashboard_restart_and_include_uploads(runner, tmp_path):
    ledger = Ledger(runner.db)
    ledger.record_bill(RawEmail(message_id="telegram", sender="", subject="", body=""),
                       BillRecord(vendor="Telegram Utility", amount=50))
    with TestClient(create_app(runner), base_url="http://localhost") as client:
        response = client.post("/run/upload?filename=bill.txt",
                               content=b"Vendor: Uploaded Utility\nTotal Due: INR 75\n")
        assert response.status_code == 202
        assert "COMPLETE" in client.get("/events").text
    restarted = RunSupervisor(db=runner.db, traces=tmp_path / "traces")
    with TestClient(create_app(restarted), base_url="http://localhost") as client:
        assert client.get("/status").json()["run_id"] is None
        bills = client.get("/controls").json()["recent_bills"]
        assert {bill["vendor"] for bill in bills} == {"Telegram Utility", "Uploaded Utility"}
        assert client.get("/status").json()["burn"]["INR"]["monthly"] == 50
