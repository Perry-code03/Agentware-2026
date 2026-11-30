"""Exercise dashboard and notification readers across stored report versions."""

import json
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from src.monitor import create_app
from src.reports import mark_alert_sent, reports_for_run
from src.supervisor import RunSupervisor


@pytest.fixture
def finished_upload(tmp_path, monkeypatch, no_live_plan_results):
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.setenv("TELEGRAM_ENABLED", "false")
    monkeypatch.setenv("LLM_API_KEY", " ")
    monkeypatch.setenv("LLM_API_KEY_FALLBACK", " ")
    runner = RunSupervisor(db=tmp_path / "test.db", traces=tmp_path / "traces",
                           reminders=tmp_path / "reminders", kill_flag=tmp_path / "kill.flag")
    with TestClient(create_app(runner), base_url="http://localhost") as client:
        response = client.post("/run/upload?filename=bill.txt",
                               content=b"Vendor: Fixture Fiber\nPlan Name: Home\nTotal Due: INR 499")
        assert response.status_code == 202
        run_id = response.json()["run_id"]
        assert "event: run_end" in client.get("/events", params={"run_id": run_id}).text
        [saved] = client.get("/reports").json()
        yield client, runner.upload_db, run_id, saved["id"]


def _terminal(client, run_id):
    status = client.get("/api/status", params={"run_id": run_id})
    assert status.status_code == 200
    assert status.json()["status"] == "READY"
    stream = client.get("/events", params={"run_id": run_id}).text
    done = json.loads(stream.split("event: run_end\ndata: ")[1].splitlines()[0])
    assert done == status.json()["outcome"]
    return done


def test_saved_report_retains_known_fields_across_writer_versions(finished_upload):
    client, db, run_id, message_id = finished_upload
    with closing(sqlite3.connect(db)) as connection, connection:
        raw, = connection.execute("SELECT payload FROM bill_reports WHERE message_id=?", (message_id,)).fetchone()
        saved = json.loads(raw)
        saved["note"] = "Retained from the writer"
        saved["bill"].pop("plan_name")
        saved["cheaper_plans"] = [{"provider": "Fixture", "plan_name": "Lite", "monthly_price": 249,
                                   "annual_savings": 3000, "url": "https://example.org/lite"}]
        for section in (saved, saved["bill"], saved["anomalies"], saved["actions_taken"],
                        saved["security_report"], saved["cheaper_plans"][0]):
            section["future_field"] = {"added_by": "newer writer"}
        connection.execute("UPDATE bill_reports SET payload=? WHERE message_id=?", (json.dumps(saved), message_id))

    [report] = client.get("/reports").json()
    assert report["bill"]["vendor"] == "Fixture Fiber" and report["bill"]["amount"] == 499
    assert report["bill"]["plan_name"] is None and report["note"] == "Retained from the writer"
    assert report["cheaper_plans"][0]["source"] is None and report["cheaper_plans"][0]["monthly_price"] == 249
    assert "future_field" not in json.dumps(report)
    assert _terminal(client, run_id)["report"] == report
    assert reports_for_run(db, run_id)[0]["cheaper_plans"] == report["cheaper_plans"]


def test_legacy_math_block_keeps_its_verdict_and_only_counts_firewall_redactions(finished_upload):
    client, db, run_id, message_id = finished_upload
    math = "Declared total INR 0.00 differs from reconciled total INR 649.00 by INR 649.00."
    sanitized = "Removed hidden HTML content"
    with closing(sqlite3.connect(db)) as connection, connection:
        raw, = connection.execute("SELECT payload FROM bill_reports WHERE message_id=?", (message_id,)).fetchone()
        saved = json.loads(raw)
        saved.update(status="BLOCKED", blocked_stage="BILL_MATH_AUDIT", blocked_reason="BILL_MATH_MISMATCH")
        saved["security_report"] = {"firewall_warnings": [sanitized, math], "redacted_count": 2}
        connection.execute("UPDATE bill_reports SET payload=? WHERE message_id=?", (json.dumps(saved), message_id))

    [report] = client.get("/reports").json()
    security = report["security_report"]
    assert report["status"] == "BLOCKED" and report["blocked_reason"] == "BILL_MATH_MISMATCH"
    assert security["firewall_warnings"] == [sanitized] and security["redacted_count"] == 1
    assert security["math_warnings"] == [math]
    assert reports_for_run(db, run_id)[0]["security_report"] == security


def test_invalid_saved_payload_cannot_hide_valid_reports_or_interrupt_run_end(finished_upload):
    client, db, run_id, message_id = finished_upload
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("INSERT INTO processed_messages VALUES ('damaged',NULL,NULL,'2099-01-01')")
        connection.execute("INSERT INTO bill_reports VALUES ('damaged',?,?)", (run_id, "{unfinished"))
    [report] = client.get("/reports").json()
    assert report["id"] == message_id
    assert _terminal(client, run_id)["report"] == report
    assert [row["id"] for row in reports_for_run(db, run_id)] == [message_id]
    mark_alert_sent(db, run_id)
    assert reports_for_run(db, run_id)[0]["actions_taken"]["alert_sent"] is True

    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("UPDATE bill_reports SET payload=json_remove(payload, '$.bill.amount') WHERE message_id=?",
                           (message_id,))
    assert reports_for_run(db, run_id) == []
    terminal = _terminal(client, run_id)
    assert terminal["status"] == "COMPLETED" and terminal["report"] is None
    [fallback] = client.get("/reports").json()
    assert fallback["bill"]["vendor"] == "Fixture Fiber" and fallback["bill"]["amount"] == 499
    assert fallback["status"] == "FAILED" and fallback["blocked_stage"] == "REPORT_READ"
