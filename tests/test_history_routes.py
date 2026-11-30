import csv
from datetime import UTC, datetime, timedelta
from io import StringIO
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from src.audit import Trace
from src.ledger import Ledger
from src.mock_mail import inject_test_email
from src.monitor import create_app
from src.schemas import BillRecord, RawEmail
from src.supervisor import RunSupervisor


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", " ")
    monkeypatch.setenv("MAIL_MODE", "mock")
    monkeypatch.setenv("MOCK_MAIL_DIR", str(tmp_path / "mail"))
    runner = RunSupervisor(db=tmp_path / "ledger.db", traces=tmp_path / "traces",
                           reminders=tmp_path / "reminders", kill_flag=tmp_path / "kill.flag")
    with TestClient(create_app(runner), base_url="http://localhost") as client:
        yield client, runner


def _record(db, identifier, vendor, *, days=2, trial=False):
    today = datetime.now(UTC).date()
    due = today + timedelta(days=days)
    email = RawEmail(message_id=identifier, sender="", subject="", body="")
    bill = BillRecord(vendor=vendor, plan_name="Standard, monthly", amount=49.5, currency="USD",
                      renewal_date=today + timedelta(days=30) if trial else due,
                      is_free_trial=trial, trial_end_date=due if trial else None)
    Ledger(db).record_bill(email, bill)


def test_export_downloads_all_ledger_rows_and_neutralizes_formulas(dashboard):
    client, runner = dashboard
    assert len(list(csv.reader(StringIO(client.get("/export/csv").text)))) == 1
    _record(runner.db, "one", "Home, Inc.")
    _record(runner.db, "two", "=HYPERLINK(1)")
    _record(runner.upload_db, "upload", "Upload only")
    response = client.get("/export/csv")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"] == 'attachment; filename="billgate_ledger.csv"'
    rows = list(csv.DictReader(StringIO(response.text)))
    assert list(rows[0]) == ["vendor", "plan_name", "amount", "currency", "billing_cycle",
                             "renewal_date", "is_free_trial", "anomaly_flag", "created_at"]
    assert [row["vendor"] for row in rows] == ["Home, Inc.", "'=HYPERLINK(1)"]
    assert rows[0]["plan_name"] == "Standard, monthly" and rows[0]["amount"] == "49.5"


def test_renewals_prioritize_trial_end_exclude_past_and_limit_to_three(dashboard):
    client, runner = dashboard
    assert client.get("/renewals").json() == []
    _record(runner.db, "later", "Later", days=9)
    _record(runner.db, "past", "Past", days=-1)
    _record(runner.db, "third", "Third", days=4)
    _record(runner.upload_db, "trial", "Trial", days=2, trial=True)
    _record(runner.db, "today", "Today", days=0)
    result = client.get("/renewals").json()
    assert [(row["vendor"], row["days_left"]) for row in result] == [
        ("Today", 0), ("Trial", 2), ("Third", 4),
    ]


def test_traces_list_parsed_events_and_reject_unsafe_paths(dashboard, tmp_path):
    client, runner = dashboard
    assert client.get("/traces").json() == []
    trace = Trace(runner.traces, "saved")
    entry = trace.append("FIREWALL_SCAN", policy_verdict="REDACTED",
                         security_warnings=["Fixture warning"], tokens_used=20, cost_usd=.001)
    verify_url = f"/traces/{trace.path.name}/verify"
    assert client.get(verify_url).json()["verified"] is True
    with trace.path.open("ab") as output:
        output.write(b'{"interrupted":')
    assert client.get(verify_url).json()["verified"] is False
    (runner.traces / "notes.jsonl").write_text("{}\n", encoding="utf-8")
    outside = Trace(tmp_path, "outside")
    outside.append("PRIVATE")
    link = runner.traces / "run_link.jsonl"
    try:
        link.symlink_to(outside.path)
    except OSError:
        pass  # Windows may require Developer Mode to create symlinks.
    assert [item["filename"] for item in client.get("/traces").json()] == [trace.path.name]
    assert client.get(f"/traces/{trace.path.name}").json()["events"] == [entry]
    for name in ("%2e%2e%2frun_outside.jsonl", "%2e%2e%5crun_outside.jsonl",
                 "run_saved.jsonl%3A%3A%24DATA", "notes.jsonl", "run_link.jsonl"):
        assert client.get("/traces/" + name).status_code == 404
        assert client.get("/traces/" + name + "/verify").status_code == 404


def test_clear_mock_mailbox_preserves_ledger_and_scenario_progress(dashboard):
    client, runner = dashboard
    _record(runner.db, "bill", "Home Fiber")
    eml, pdf = inject_test_email("normal")
    original = pdf.read_bytes()
    assert client.post("/mock-mail/clear", headers={"Origin": "https://example.org"}).status_code == 403
    assert eml.is_file() and pdf.is_file()
    cleared = client.post("/mock-mail/clear")
    assert cleared.status_code == 200
    assert cleared.json()["inbox"] == cleared.json()["drafts"] == []
    assert not eml.exists() and not pdf.exists()
    assert Ledger(runner.db).is_processed("bill")
    assert client.get("/mock-mail").json()["progress"]["normal"] == {"sent": 1, "total": 6}
    _, duplicate = inject_test_email("duplicate")
    assert duplicate.read_bytes() == original


def test_reset_archives_only_run_traces_and_starts_a_fresh_mail_trace(dashboard, tmp_path, monkeypatch):
    client, runner = dashboard
    monkeypatch.setattr("src.mail_control.imap_configured", lambda: True)
    assert client.post("/mail-mode", json={"mode": "gmail"}).status_code == 200
    mode_trace, = runner.traces.glob("run_*.jsonl")
    note = runner.traces / "notes.jsonl"
    note.write_bytes(b"keep me")
    archive = tmp_path / "backups" / "cleared_traces"
    originals = []
    for state in ("first", "second"):
        trace = Trace(runner.traces, "same")
        trace.append(state)
        originals.append(trace.path.read_bytes())
        assert client.post("/reset").status_code == 200
        assert client.get("/traces").json() == []
        assert client.get(f"/traces/{mode_trace.name}").status_code == 404
    assert sorted(path.read_bytes() for path in archive.rglob(trace.path.name)) == sorted(originals)
    assert note.read_bytes() == b"keep me"
    assert client.post("/mail-mode", json={"mode": "mock"}).status_code == 200
    fresh, = client.get("/traces").json()
    assert fresh["filename"] != mode_trace.name
    detail = client.get(f"/traces/{fresh['filename']}").json()
    assert [event["mode"] for event in detail["events"]] == ["mock"]


def test_reset_keeps_ledger_and_active_traces_if_archiving_fails(dashboard, tmp_path):
    client, runner = dashboard
    _record(runner.db, "bill", "Home Fiber")
    trace = Trace(runner.traces)
    trace.append("COMPLETE")
    (tmp_path / "backups").write_bytes(b"not a directory")
    assert client.post("/reset").status_code == 409
    assert trace.path.is_file() and Ledger(runner.db).is_processed("bill")


def test_mock_mail_progress_refusals_and_reset_replay(dashboard, monkeypatch):
    client, runner = dashboard
    decks = (
        ("normal", 6, "All 6 sample normal bills sent — click Reset Ledger to replay"),
        ("trial", 3, "All 3 sample trial bills sent — click Reset Ledger to replay"),
        ("trap", 4, "All 4 security trap scenarios sent — click Reset Ledger to replay"),
    )
    def mailbox():
        response = client.get("/mock-mail")
        assert response.status_code == 200
        return response.json()

    def assert_refused(kind, message):
        before = mailbox()
        runner.automation_paused = False
        response = client.post(f"/mock-mail/send?kind={kind}")
        runner.automation_paused = True
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "NOT_QUEUED" and body["message"] == message
        assert body.get("run_id") is None
        assert mailbox() == before

    start = Mock(side_effect=AssertionError("A refused sample must not start the worker"))
    monkeypatch.setattr(runner, "start", start)
    initial = {kind: {"sent": 0, "total": total} for kind, total, _ in decks}
    assert mailbox()["progress"] == initial
    assert_refused("duplicate", "Send a Normal Bill first to test duplicate detection")
    for kind, count, exhausted in decks:
        for sent in range(1, count + 1):
            response = client.post(f"/mock-mail/send?kind={kind}")
            assert response.status_code == 200 and response.json()["status"] == "UNSEEN"
            assert mailbox()["progress"][kind] == {"sent": sent, "total": count}
        assert_refused(kind, exhausted)
    assert len(mailbox()["inbox"]) == 13
    assert client.post("/reset").status_code == 200
    assert mailbox()["progress"] == initial and mailbox()["inbox"] == []
    assert_refused("duplicate", "Send a Normal Bill first to test duplicate detection")
    assert client.post("/mock-mail/send?kind=normal").json()["status"] == "UNSEEN"
    replay = mailbox()
    assert replay["progress"]["normal"] == {"sent": 1, "total": 6}
    assert "AirNet" in replay["inbox"][0]["subject"]
    start.assert_not_called()
