import json
from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock

import pytest

from src import agent, google_sync
from src.google_auth import GoogleSyncError, SCOPES, authorize_google
from src.ledger import Ledger
from src.reports import latest_run_report
from src.schemas import BillRecord, RawEmail


def _connected(tmp_path, monkeypatch):
    token = tmp_path / "token.json"
    token.write_text(json.dumps({
        "refresh_token": "fixture-only", "client_id": "fixture-client", "client_secret": "fixture-secret",
        "scopes": list(SCOPES),
    }), encoding="utf-8")
    monkeypatch.setenv("GOOGLE_OAUTH_ENABLED", "true")
    monkeypatch.setenv("GOOGLE_TOKEN_PATH", str(token))
    monkeypatch.setenv("MAIL_MODE", "real")


def _message(text, attachment=None):
    email = EmailMessage()
    email["Subject"] = "Invoice"
    email["From"] = "billing@example.org"
    email.set_content(text)
    if attachment:
        email.add_attachment(attachment, maintype="application", subtype="pdf", filename="invoice.pdf")
    return {"raw": urlsafe_b64encode(email.as_bytes()).decode()}


def _client(monkeypatch):
    client = Mock()
    client.execute.side_effect = lambda request: request.execute()
    monkeypatch.setattr(google_sync, "GoogleClient", Mock(return_value=client))
    return client


def test_missing_token_is_noop_and_audited(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_OAUTH_ENABLED", "true")
    monkeypatch.setenv("GOOGLE_TOKEN_PATH", str(tmp_path / "missing.json"))
    mock_client = Mock()
    monkeypatch.setattr(google_sync, "GoogleClient", mock_client)
    bill = BillRecord(vendor="Example Broadband", amount=1700, renewal_date=date(2026, 12, 3))
    assert not google_sync.fetch_unread_bill_emails()
    assert google_sync.create_calendar_reminder(bill, "sample", trace_dir=tmp_path) is None
    assert google_sync.create_gmail_draft({"id": 1}, "sample", trace_dir=tmp_path) is None
    assert (tmp_path / "run_sample.jsonl").read_text().count("google_sync_skipped") == 2
    mock_client.assert_not_called()


def test_desktop_oauth_persists_token_and_rejects_custom_token_host(tmp_path, monkeypatch):
    from google_auth_oauthlib.flow import InstalledAppFlow

    config = {"installed": {"auth_uri": "https://accounts.google.com/o/oauth2/auth",
                            "token_uri": "https://oauth2.googleapis.com/token"}}
    credentials, token = tmp_path / "credentials.json", tmp_path / "token.json"
    credentials.write_text(json.dumps(config), encoding="utf-8")
    flow = Mock()
    flow.run_local_server.return_value.has_scopes.return_value = True
    flow.run_local_server.return_value.to_json.return_value = '"fixture-token"'
    create = Mock(return_value=flow)
    monkeypatch.setattr(InstalledAppFlow, "from_client_config", create)
    authorize_google(paths=(credentials, token), kill_flag=tmp_path / "kill.flag")
    assert token.read_text(encoding="utf-8") == '"fixture-token"'
    assert create.call_args.kwargs["autogenerate_code_verifier"] is True
    assert flow.run_local_server.call_args.kwargs["host"] == "127.0.0.1"
    config["installed"]["token_uri"] = "https://example.org/token"
    credentials.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(GoogleSyncError, match="Desktop app JSON"):
        authorize_google(paths=(credentials, token), kill_flag=tmp_path / "kill.flag")
    create.assert_called_once()


def test_gmail_reads_recent_unread_and_preserves_pdf(tmp_path, monkeypatch):
    _connected(tmp_path, monkeypatch)
    client = _client(monkeypatch)
    messages = client.service.users().messages()
    messages.list.return_value.execute.return_value = {"messages": [{"id": "old"}, {"id": "invoice"}]}
    sample = Path(__file__).resolve().parents[1] / "samplebroadbandbill.pdf"
    messages.get.return_value.execute.return_value = _message("See attached invoice.", sample.read_bytes())
    [email] = google_sync.fetch_unread_bill_emails(is_processed=lambda key: key == "google:old")
    assert email.message_id == "google:invoice" and email.has_pdf_attachment
    assert messages.list.call_args.kwargs["labelIds"] == ["UNREAD"]
    assert {"is:unread", "newer_than:30d"} <= set(messages.list.call_args.kwargs.get("q", "").split())
    messages.get.assert_called_once_with(userId="me", id="invoice", format="raw")
    client.service.users().drafts().create.assert_not_called()


def test_gmail_reaches_new_mail_after_500_processed_ids(tmp_path, monkeypatch):
    _connected(tmp_path, monkeypatch)
    messages = _client(monkeypatch).service.users().messages()
    ids = [f"old-{i}" for i in range(501)] + ["invoice-a", "invoice-b", "untouched"]

    def list_page(*, pageToken=None, maxResults, **kwargs):
        offset = int(pageToken or 0)
        end = offset + maxResults
        response = {"messages": [{"id": identifier} for identifier in ids[offset:end]]}
        if end < len(ids):
            response["nextPageToken"] = str(end)
        request = Mock()
        request.execute.return_value = response
        return request

    messages.list.side_effect = list_page
    messages.get.return_value.execute.return_value = _message("Fixture invoice")
    emails = google_sync.fetch_unread_bill_emails(
        2, is_processed=lambda key: key.startswith("google:old-"), kill_flag=tmp_path / "kill.flag",
    )
    assert [email.message_id for email in emails] == ["google:invoice-a", "google:invoice-b"]
    assert [call.kwargs["id"] for call in messages.get.call_args_list] == ["invoice-a", "invoice-b"]
    assert all("newer_than:30d" in call.kwargs["q"].split() for call in messages.list.call_args_list)


def test_gmail_handles_overlapping_pages_and_a_page_token_cycle(tmp_path, monkeypatch):
    _connected(tmp_path, monkeypatch)
    messages = _client(monkeypatch).service.users().messages()
    pages = {
        None: {"messages": [{"id": "first"}], "nextPageToken": "a"},
        "a": {"nextPageToken": "b"},
        "b": {"messages": [{"id": "first"}, {"id": "second"}], "nextPageToken": "a"},
    }

    def list_page(*, pageToken=None, **kwargs):
        request = Mock()
        request.execute.return_value = pages[pageToken]
        return request

    messages.list.side_effect = list_page
    messages.get.return_value.execute.return_value = _message("Fixture invoice")
    emails = google_sync.fetch_unread_bill_emails(kill_flag=tmp_path / "kill.flag")
    assert [email.message_id for email in emails] == ["google:first", "google:second"]
    assert [call.kwargs.get("pageToken") for call in messages.list.call_args_list] == [None, "a", "b"]
    assert [call.kwargs["id"] for call in messages.get.call_args_list] == ["first", "second"]


@pytest.mark.parametrize("expire_cursor", [False, True])
def test_watchdog_resumes_a_capped_gmail_search_after_restart(tmp_path, monkeypatch, expire_cursor):
    from googleapiclient.errors import HttpError
    from httplib2 import Response

    _connected(tmp_path, monkeypatch)
    monkeypatch.setattr(google_sync, "_MAX_GMAIL_LIST_PAGES", 2)
    monkeypatch.setenv("TELEGRAM_ENABLED", "false")
    db = tmp_path / "ledger.db"
    ledger = Ledger(db)
    for i in range(2):
        ledger.record_disposition(RawEmail(message_id=f"google:seen-{i}", subject="", sender="", body=""))
    messages = _client(monkeypatch).service.users().messages()
    pages = {
        None: {"messages": [{"id": "seen-0"}], "nextPageToken": "one"},
        "one": {"messages": [{"id": "seen-1"}], "nextPageToken": "two"},
        "two": {"messages": [{"id": "invoice"}]},
    }

    def list_page(*, pageToken, **kwargs):
        request = Mock()
        if pageToken not in pages:
            request.execute.side_effect = HttpError(Response({"status": "400"}), b"Invalid page token")
        else:
            request.execute.return_value = pages[pageToken]
        return request

    messages.list.side_effect = list_page
    messages.get.return_value.execute.return_value = _message("Vendor: Example Fiber\nTotal Due: INR 499")

    def poll():
        guard = agent.BillGuard(Ledger(db), offline_extraction=True, offline_pricing=True,
                                local_actions_only=True, trace_dir=tmp_path, reminder_dir=tmp_path)
        return guard.run()

    assert poll() == 0
    if expire_cursor:
        pages[None] = pages.pop("two")
    assert poll() == 1
    assert Ledger(db).is_processed("google:invoice")
    tokens = [call.kwargs["pageToken"] for call in messages.list.call_args_list]
    assert tokens == [None, "one", "two"] + ([None] if expire_cursor else [])


@pytest.mark.parametrize(("requested", "expected"), [(0, 0), (7, 7), (100, 10)])
def test_gmail_honors_requested_count_within_run_budget(tmp_path, monkeypatch, requested, expected):
    _connected(tmp_path, monkeypatch)
    messages = _client(monkeypatch).service.users().messages()
    messages.list.return_value.execute.return_value = {"messages": [{"id": str(i)} for i in range(12)]}
    messages.get.return_value.execute.return_value = _message("Fixture invoice")
    emails = google_sync.fetch_unread_bill_emails(requested, kill_flag=tmp_path / "kill.flag")
    assert [email.message_id for email in emails] == [f"google:{i}" for i in range(expected)]
    assert messages.get.call_count == expected
    if requested == 0:
        messages.list.assert_not_called()


def test_calendar_event_two_days_before_due_and_idempotent(tmp_path, monkeypatch):
    _connected(tmp_path, monkeypatch)
    client = _client(monkeypatch)
    events = client.service.events()
    events.insert.return_value.execute.return_value = {
        "id": "event-fixture", "htmlLink": "https://calendar.google.com/calendar/event?eid=fixture",
    }
    bill = BillRecord(vendor="Example Broadband", amount=1700, renewal_date=date(2026, 12, 3))
    kwargs = {"db": tmp_path / "ledger.db", "trace_dir": tmp_path, "kill_flag": tmp_path / "kill.flag"}
    first = google_sync.create_calendar_reminder(bill, "first", **kwargs)
    assert google_sync.create_calendar_reminder(bill, "second", **kwargs) == first
    events.insert.assert_called_once()
    args = events.insert.call_args.kwargs
    assert args["body"]["start"] == {"date": "2026-12-01"}
    assert args["sendUpdates"] == "none" and "attendees" not in args["body"]
    kwargs["kill_flag"].touch()
    assert google_sync.create_calendar_reminder(bill, "paused", **kwargs) is None
    events.insert.assert_called_once()


def test_real_pipeline_and_approval_only_create_one_unsent_draft(tmp_path, monkeypatch):
    _connected(tmp_path, monkeypatch)
    client = _client(monkeypatch)
    users = client.service.users()
    messages = users.messages()
    messages.list.return_value.execute.return_value = {"messages": [{"id": "bill"}]}
    due = date.today() + timedelta(days=14)
    messages.get.return_value.execute.return_value = _message(
        f"Vendor: Example Broadband\nBilling Cycle: Monthly\nTotal Due: INR 1499\nRenewal Date: {due}\n"
    )
    users.drafts().create.return_value.execute.return_value = {"id": "draft-fixture"}
    client.service.events().insert.return_value.execute.return_value = {"id": "event-fixture"}
    monkeypatch.setenv("BILLGUARD_VENDOR_CONTACTS", '{"Example Broadband":"billing@example.org"}')
    monkeypatch.setattr(agent, "find_cheaper_plans", lambda *args: [])
    ledger = Ledger(tmp_path / "ledger.db")
    prior = RawEmail(message_id="previous", sender="", subject="", body="")
    ledger.record_bill(prior, BillRecord(vendor="Example Broadband", amount=899),
                       recorded_at=datetime.now(UTC) - timedelta(days=31))
    watcher = agent.BillGuard(ledger, offline_extraction=True, notify_webhook=False, trace_dir=tmp_path/"traces",
                              reminder_dir=tmp_path/"reminders", kill_flag=tmp_path/"kill.flag")
    assert watcher.run() == 1
    [pending] = ledger.preferences.pending()
    kwargs = {"db": ledger.path, "trace_dir": watcher.trace_dir, "kill_flag": watcher.kill_flag}
    assert google_sync.create_gmail_draft(pending, watcher.run_id, **kwargs) is None
    users.drafts().create.assert_not_called()
    result = ledger.preferences.resolve(pending["id"], True, tmp_path/"drafts", watcher.trace_dir,
                                        kill_flag=watcher.kill_flag)
    assert result["draft"] and result["gmail_draft_appended"]
    assert google_sync.create_gmail_draft(pending, watcher.run_id, **kwargs) == "draft-fixture"
    users.drafts().create.assert_called_once()
    mime = urlsafe_b64decode(users.drafts().create.call_args.kwargs["body"]["message"]["raw"])
    assert b"To: billing@example.org" in mime and b"Message-ID:" in mime
    users.drafts().send.assert_not_called()
    messages.send.assert_not_called()
    report = latest_run_report(watcher.run_id, ledger.path)["actions_taken"]
    assert report["google_event_id"] == "event-fixture" and report["gmail_draft_id"] == "draft-fixture"
    assert report["reminder_filename"] and list(watcher.reminder_dir.glob("*.ics"))
