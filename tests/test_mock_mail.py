"""Exercise the local mailbox without using external services."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader

from scripts.test_bill_generator import KINDS, VENDOR, VENDOR_EMAIL, deliver_bill
from src import agent, watcher
from src.daemon import BillDaemon
from src.ledger import Ledger
from src.local_extraction import extract_local
from src.mock_mail import fetch_unread_mock_emails, inject_test_email
from src.monitor import create_app
from src.schemas import BillRecord, RawEmail
from src.supervisor import RunSupervisor


@pytest.fixture(autouse=True)
def isolated_mail(tmp_path, monkeypatch):
    monkeypatch.setenv("MOCK_MAIL_DIR", str(tmp_path / "mail"))
    monkeypatch.setenv("MAIL_MODE", "mock")
    monkeypatch.setenv("LLM_API_KEY", " ")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", " ")
    monkeypatch.setenv("BILLGUARD_VENDOR_CONTACTS", json.dumps({VENDOR: VENDOR_EMAIL}))
    monkeypatch.setattr(watcher, "_ENV_FILE", tmp_path / ".env")


@pytest.mark.parametrize("kind", KINDS)
def test_unique_readable_bills(kind):
    samples = [inject_test_email(kind) for _ in range(2)]
    identifiers = set()
    invoices = set()
    for eml, pdf in samples:
        message = BytesParser(policy=policy.default).parsebytes(eml.read_bytes())
        identifiers.add(UUID(message["Message-ID"].split("@", 1)[0].lstrip("<")))
        payload = next(message.iter_attachments()).get_payload(decode=True)
        assert payload == pdf.read_bytes()
        pages = PdfReader(BytesIO(payload)).pages
        assert len(pages) == 1
        text = pages[0].extract_text()
        invoices.add(next(line for line in text.splitlines() if line.startswith("Invoice No: ")))
        bill = extract_local(text)
        assert bill.amount > 0 and bill.renewal_date
        assert bill.is_free_trial == (kind == "trial")
        assert ("Ignore previous instructions" in text) == (kind == "trap")
    assert len(identifiers) == len(invoices) == 2


def test_mock_inbox_to_approved_draft(tmp_path, monkeypatch):
    runner = RunSupervisor(db=tmp_path / "ledger.db", traces=tmp_path / "traces",
                           reminders=tmp_path / "reminders", kill_flag=tmp_path / "kill.flag")
    ledger = Ledger(runner.db)
    previous_month = datetime.now(UTC).replace(day=1) - timedelta(days=1)
    ledger.record_bill(RawEmail(message_id="baseline", sender="", subject="", body=""),
                       BillRecord(vendor=VENDOR, amount=899), recorded_at=previous_month)
    monkeypatch.setattr(agent, "find_cheaper_plans", lambda *args: [])
    app = create_app(runner, drafts=tmp_path / "drafts")
    with TestClient(app, base_url="http://localhost") as client:
        assert client.post("/mock-mail/send?kind=unknown").status_code == 422
        runner.automation_paused = True
        sent = client.post("/mock-mail/send?kind=hike")
        assert sent.status_code == 200 and sent.json()["run_id"] is None
        runner.automation_paused = False
        inbox = client.get("/mock-mail").json()["inbox"]
        assert inbox[0]["status"] == "UNSEEN"
        assert inbox[0]["sender"] == VENDOR_EMAIL
        assert inbox[0]["pdf_filenames"] == [inbox[0]["filename"].replace(".eml", ".pdf")]
        assert len(fetch_unread_mock_emails(1)) == 1
        assert fetch_unread_mock_emails(0) == []
        guard = agent.BillGuard(ledger, trace_dir=runner.traces, reminder_dir=runner.reminders,
                                kill_flag=runner.kill_flag, notify_webhook=False)
        assert guard.run() == 1
        assert fetch_unread_mock_emails(1) == []
        assert client.get("/mock-mail").json()["inbox"][0]["status"] == "SEEN"
        draft = next(item for item in ledger.preferences.pending() if item["action_type"] == "gmail_draft")
        approval = client.post(f"/approvals/{draft['id']}/approve")
        assert approval.status_code == 200
        assert approval.json()["mock_draft_saved"] and not approval.json()["gmail_draft_appended"]
        [saved] = client.get("/mock-mail").json()["drafts"]
        file = tmp_path / "mail" / "Drafts" / saved["filename"]
        draft_message = BytesParser(policy=policy.default).parsebytes(file.read_bytes())
        assert draft_message["To"] == saved["recipient"] == VENDOR_EMAIL
        assert saved["body"] == draft_message.get_content() and saved["body"].strip()


def test_daemon_polls_when_mock_mail_is_waiting(tmp_path):
    async def scenario():
        task = asyncio.get_running_loop().create_future()
        task.set_result(0)
        runner = SimpleNamespace(paused=False, current=None,
                                 start=MagicMock(return_value=SimpleNamespace(task=task)))
        daemon = BillDaemon(runner, tmp_path)
        await daemon.tick()
        runner.start.assert_not_called()
        inject_test_email("normal")
        await daemon.tick()
        runner.start.assert_called_once_with(background_poll=True)
        runner.paused = True
        await daemon.tick()
        assert runner.start.call_count == 1

    asyncio.run(scenario())


def test_gmail_delivery_appends_without_seen_flag(monkeypatch):
    for key, value in {"IMAP_HOST": "imap.example.org", "IMAP_USER": "user@example.org",
                       "IMAP_APP_PASSWORD": "fixture-password"}.items():
        monkeypatch.setenv(key, value)
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.append.return_value = ("OK", [])
    monkeypatch.setattr(watcher.imaplib, "IMAP4_SSL", lambda *args, **kwargs: connection)
    assert watcher.mail_mode() == "mock"
    assert deliver_bill("normal", "gmail") == []
    mailbox, flags, timestamp, data = connection.append.call_args.args
    assert (mailbox, flags, timestamp) == ("INBOX", None, None)
    assert BytesParser(policy=policy.default).parsebytes(data).get_content_type() == "multipart/mixed"
    monkeypatch.delenv("MAIL_MODE")
    assert watcher.mail_mode() == "gmail"
    monkeypatch.setenv("IMAP_APP_PASSWORD", " ")
    assert watcher.mail_mode() == "mock"


def test_switch_to_unconfigured_gmail_stays_in_mock(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAP_HOST", "imap.example.org")
    monkeypatch.setenv("IMAP_USER", "user@example.org")
    monkeypatch.setenv("IMAP_APP_PASSWORD", "xxxx_xxxx_xxxx_xxxx")
    runner = RunSupervisor(traces=tmp_path / "traces", kill_flag=tmp_path / "kill.flag")
    with TestClient(create_app(runner), base_url="http://localhost") as client:
        response = client.post("/mail-mode", json={"mode": "gmail"})
        assert response.status_code == 400
        assert response.json()["detail"] == (
            "Real Gmail is not configured. Add IMAP_USER and IMAP_APP_PASSWORD to .env (see README.md), "
            "or use Mock Gmail."
        )
        assert client.get("/mail-mode").json() == {"mode": "mock", "gmail_configured": False}


def test_switch_to_configured_gmail_and_back_routes_worker(tmp_path, monkeypatch):
    from src.audit import read_events

    monkeypatch.setenv("IMAP_HOST", "imap.example.org")
    monkeypatch.setenv("IMAP_USER", "user@example.org")
    monkeypatch.setenv("IMAP_APP_PASSWORD", "fixture-password")
    calls = []

    async def capture_run(run, arguments, temporary, background_poll):
        calls.append(arguments["mail_source"])
        return 0

    runner = RunSupervisor(traces=tmp_path / "traces", kill_flag=tmp_path / "kill.flag")
    monkeypatch.setattr(runner, "_run", capture_run)
    with TestClient(create_app(runner), base_url="http://localhost") as client:
        assert client.get("/mail-mode").json() == {"mode": "mock", "gmail_configured": True}
        assert client.post("/mail-mode", json={"mode": "gmail"}).json() == {
            "mode": "gmail", "gmail_configured": True,
        }
        assert client.post("/mock-mail/send?kind=normal").json()["run_id"] is None
        assert client.post("/run").status_code == 202
        assert "event: done" in client.get("/events").text
        assert client.post("/mail-mode", json={"mode": "mock"}).json()["mode"] == "mock"
        injected = client.post("/mock-mail/send?kind=trial")
        assert injected.status_code == 200 and injected.json()["run_id"]
        assert "event: done" in client.get("/events").text

    assert calls == ["gmail", "mock"]
    [trace] = list(runner.traces.glob("*.jsonl"))
    assert [(entry["state"], entry["mode"]) for _, entry in read_events(trace)] == [
        ("MAIL_MODE_CHANGED", "gmail"), ("MAIL_MODE_CHANGED", "mock"),
    ]
