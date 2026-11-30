"""Verify review output and the persistent stop control through normal routes."""

import json
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress

import pytest
from fastapi.testclient import TestClient

from src.audit import Trace, read_events
from src.ledger import Ledger
from src.monitor import create_app
from src.supervisor import RunSupervisor
from src.telegram_report import render_report


@pytest.fixture
def runner(tmp_path):
    return RunSupervisor(db=tmp_path / "live.db", traces=tmp_path / "traces",
                         reminders=tmp_path / "reminders", kill_flag=tmp_path / "kill.flag")


def _events(client):
    return [json.loads(line[6:]) for line in client.get("/events").text.splitlines()
            if line.startswith("data: ")]


def test_uploaded_review_is_visible_and_source_scoped(runner, tmp_path):
    app = create_app(runner, drafts=tmp_path / "drafts")
    ledger = Ledger(runner.db)
    ledger.preferences.hold("live", "live-msg", "Live vendor", "unknown_vendor", "Inspect")
    text = b"Vendor: Example Water\nTotal Due: GBP 94.20\nSubtotal: GBP 80.70"
    with TestClient(app, base_url="http://localhost") as client:
        assert client.post("/run/upload?filename=water.txt", content=text).status_code == 202
        events = _events(client)
        assert "GBP 13.50" in render_report(events[-1]["report"])
        live, uploaded = client.get("/controls").json()["pending"]
        assert live["source"] == "live" and uploaded["source"] == "upload" and live["id"] == uploaded["id"]
        assert client.post(f"/approvals/{uploaded['id']}/approve?source=upload").status_code == 200
        assert client.get("/controls").json()["pending"] == [live]
        assert ledger.burn_rate() == {}


def test_pause_survives_restart_and_resume(runner, tmp_path):
    with TestClient(create_app(runner), base_url="http://localhost") as client:
        assert client.post("/kill").json()["paused"]
        assert client.post("/run/upload?filename=x.txt", content=b"x").status_code == 409
        assert client.post("/run").status_code == 409
    restarted = RunSupervisor(db=runner.db, kill_flag=runner.kill_flag, traces=runner.traces,
                              reminders=runner.reminders)
    with TestClient(create_app(restarted), base_url="http://localhost") as client:
        assert client.get("/controls").json()["paused"]
        assert client.post("/watcher/resume").json() == {"paused": False}
        assert client.post("/run/upload?filename=x.txt", content=b"Vendor: Example\nTotal Due: INR 20").status_code == 202
        done = _events(client)[-1]
        assert done["exit_code"] == 0 and done["report"]["status"] == "COMPLETED"


def test_kill_interrupts_approved_gmail_append(runner, tmp_path, monkeypatch):
    from src.audit import last_event

    ledger = Ledger(runner.db)
    trace = Trace(runner.traces)
    trace.append("COMPLETE", "Initial run")
    recipient = "billing@example.invalid"
    ledger.preferences.hold(trace.run_id, "draft", "Test Vendor", "gmail_draft", "Check",
                            recipient=recipient, draft_body="Review this bill.")
    item, = ledger.preferences.pending()
    # Only the approval should contact this fake IMAP server, never the background inbox poll.
    monkeypatch.setattr("src.daemon.imap_configured", lambda: False)
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(4)
        monkeypatch.setenv("BILLGUARD_VENDOR_CONTACTS", json.dumps({"Test Vendor": recipient}))
        monkeypatch.setenv("IMAP_HOST", "127.0.0.1")
        monkeypatch.setenv("IMAP_PORT", str(server.getsockname()[1]))
        monkeypatch.setenv("IMAP_USER", "test@example.invalid")
        monkeypatch.setenv("IMAP_APP_PASSWORD", "fake")
        with TestClient(create_app(runner, drafts=tmp_path / "drafts"), base_url="http://localhost") as client:
            with ThreadPoolExecutor(1) as pool:
                reply = pool.submit(client.post, f"/approvals/{item['id']}/approve")
                connection, _ = server.accept()
                with connection:
                    client.post("/kill").raise_for_status()
                    assert reply.result(timeout=2).status_code == 409
                    connection.settimeout(.25)
                    with suppress(ConnectionResetError):
                        while connection.recv(4096):
                            pass
        assert ledger.preferences.pending() == []
        assert list((tmp_path / "drafts").glob("*.eml"))
        assert last_event(trace.path)["state"] == "GMAIL_DRAFT_ATTEMPT"


def test_concurrent_trace_appends_verify_and_partial_record_fails(tmp_path):
    from src.audit import verify

    trace = Trace(tmp_path)
    with ThreadPoolExecutor(4) as pool:
        entries = list(pool.map(lambda ordinal: trace.append("STAGE", str(ordinal)), range(20)))
    assert len(entries) == 20
    assert verify(trace.path)[:2] == (True, 20)
    with trace.path.open("ab") as output:
        output.write(b'{"interrupted":')
    assert verify(trace.path)[:2] == (False, 20)


def test_approval_exports_are_distinct_across_ledgers(runner, tmp_path):
    trace = Trace(runner.traces)
    trace.append("COMPLETE")
    for db, body in ((runner.db, "Live draft"), (runner.upload_db, "Upload draft")):
        Ledger(db).preferences.hold(trace.run_id, "same-message", "Vendor", "gmail_draft", body,
                                    recipient="billing@example.invalid", draft_body=body)

    drafts = tmp_path / "drafts"
    with TestClient(create_app(runner, drafts=drafts), base_url="http://localhost") as client:
        live, upload = client.get("/controls").json()["pending"]
        assert live["id"] == upload["id"]
        names = [
            client.post(f"/approvals/{item['id']}/approve?source={item['source']}").json()["draft"]
            for item in (live, upload)
        ]
    assert names[0] != names[1]
    assert "Live draft" in (drafts / names[0]).read_text()
    assert "Upload draft" in (drafts / names[1]).read_text()
