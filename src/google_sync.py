"""Read unread Gmail and synchronize approved drafts and calendar reminders."""

import argparse
import sqlite3
from base64 import urlsafe_b64decode, urlsafe_b64encode
from contextlib import closing
from datetime import timedelta
from email.message import EmailMessage
from email.policy import SMTP
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from src.audit import Trace
from src.egress import scrub_outbound_text
from src.google_auth import GoogleClient, GoogleSyncError, authorize_google, check_stop, google_connected
from src.policy import GMAIL_DRAFTS, MAX_EMAILS_PER_RUN, PolicyEngine
from src.reminder_schedule import CHEAPER_ALTERNATIVE_FOUND, CALENDAR_SKIPPED, reminder_schedule, reminder_skipped
from src.upload import MAX_BILL_BYTES

_DB = Path("billguard.db")
_STOP = Path("kill.flag")
_MAX_GMAIL_LIST_PAGES = 100  # At 50 IDs per page, scan at most 5,000 recent unread messages per run.
_SCHEMA = """CREATE TABLE IF NOT EXISTS google_sync (
    effect TEXT PRIMARY KEY, google_event_id TEXT, google_calendar_url TEXT, gmail_draft_id TEXT
)"""


def fetch_unread_bill_emails(max_results=5, *, is_processed=None, kill_flag=_STOP, jobs=None):
    from src.watcher import parse_mailbox_email

    if not google_connected():
        return []
    PolicyEngine().check_action("fetch_unread_bills_imap")
    limit = min(MAX_EMAILS_PER_RUN, max(0, int(max_results)))
    if not limit:
        return []
    from googleapiclient.errors import HttpError

    try:
        check_stop(kill_flag)
        client = GoogleClient("gmail", "v1", kill_flag)
        messages = client.service.users().messages()
        saved = jobs.gmail_page() if jobs else None
        page = saved
        first_pending_page = None
        result = []
        seen_ids = set()
        seen_pages = {page} if page else set()
        for _ in range(_MAX_GMAIL_LIST_PAGES):
            try:
                listing = client.execute(messages.list(
                    userId="me", labelIds=["UNREAD"], q="is:unread newer_than:30d", maxResults=50, pageToken=page,
                ))
            except HttpError as error:
                if not saved or page != saved or error.resp.status != 400:
                    raise
                jobs.move_gmail_page(saved, None)
                page = saved = None
                seen_pages.clear()
                continue
            for item in listing.get("messages", []):
                identifier = "google:" + item["id"]
                if identifier in seen_ids:
                    continue
                seen_ids.add(identifier)
                if is_processed and is_processed(identifier):
                    continue
                if not result:
                    first_pending_page = page
                data = client.execute(messages.get(userId="me", id=item["id"], format="raw"))
                raw = data.get("raw", "")
                if len(raw) <= (MAX_BILL_BYTES * 8 // 3 + 8):
                    email = parse_mailbox_email(urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
                else:
                    from src.schemas import RawEmail
                    email = RawEmail(message_id=identifier, sender="", subject="", body="",
                                     ingest_error="Gmail message exceeds the local intake limit.")
                result.append(email.model_copy(update={"message_id": identifier}))
                if len(result) >= limit:
                    break
            if len(result) >= limit:
                break
            page = listing.get("nextPageToken")
            if not page or page in seen_pages:
                page = None
                break
            seen_pages.add(page)
        # Intake commits these bills after this call. Revisit their first page on retry.
        if jobs:
            jobs.move_gmail_page(saved, first_pending_page if result else page)
        return result
    except GoogleSyncError:
        raise
    except Exception as error:
        raise GoogleSyncError(f"Google Gmail intake failed ({type(error).__name__})") from None


def _remember(db, key, values=None, *, reserve=False):
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.row_factory = sqlite3.Row
        connection.execute(_SCHEMA)
        if reserve:
            return bool(connection.execute("INSERT OR IGNORE INTO google_sync(effect) VALUES (?)", (key,)).rowcount)
        if values is not None:
            connection.execute(
                "INSERT INTO google_sync VALUES (?, ?, ?, ?) ON CONFLICT(effect) DO UPDATE SET "
                "google_event_id=excluded.google_event_id, google_calendar_url=excluded.google_calendar_url, "
                "gmail_draft_id=excluded.gmail_draft_id",
                (key, values.get("google_event_id"), values.get("google_calendar_url"), values.get("gmail_draft_id")),
            )
        row = connection.execute("SELECT * FROM google_sync WHERE effect=?", (key,)).fetchone()
        return {key: row[key] for key in ("google_event_id", "google_calendar_url", "gmail_draft_id")
                if row[key]} if row else None


def _emit(trace_id, trace_dir, emit):
    if emit:
        return emit
    return Trace(trace_dir, trace_id).append


def _calendar_link(value):
    if isinstance(value, str):
        address = urlsplit(value)
        if address.scheme == "https" and address.netloc == "calendar.google.com":
            return value
    return None


def create_calendar_reminder(
    bill, trace_id, *, db=_DB, trace_dir=Path("traces"), kill_flag=_STOP, emit=None, online_alternative=False,
):
    record = _emit(trace_id, trace_dir, emit)
    if reminder_skipped(bill, online_alternative):
        record("google_calendar_skipped", CALENDAR_SKIPPED, reason=CHEAPER_ALTERNATIVE_FOUND)
        return None
    if not google_connected():
        record("google_sync_skipped", "Google Calendar is disabled or needs authorization")
        return None
    PolicyEngine().check_action("create_ics_reminder")
    if not (schedule := reminder_schedule(bill)):
        return None
    due, day, title = schedule
    key = f"{bill.vendor.casefold()}|{(bill.plan_name or '').casefold()}|{bill.currency}|{due}"
    event_id = sha256(key.encode()).hexdigest()
    try:
        check_stop(kill_flag)
        if previous := _remember(db, "calendar:" + event_id):
            record("google_sync_skipped", "Calendar reminder already exists", **previous,
                   reminder_date=day.isoformat())
            return previous
        client = GoogleClient("calendar", "v3", kill_flag)
        events = client.service.events()
        body = {"id": event_id, "summary": title,
                "start": {"date": day.isoformat()},
                "end": {"date": (day + timedelta(days=1)).isoformat()},
                "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 0}]}}
        try:
            event = client.execute(events.insert(calendarId="primary", body=body, sendUpdates="none"))
        except Exception as error:
            if getattr(getattr(error, "resp", None), "status", None) != 409:
                raise
            event = client.execute(events.get(calendarId="primary", eventId=event_id))
        outcome = {"google_event_id": event["id"], "google_calendar_url": _calendar_link(event.get("htmlLink"))}
        _remember(db, "calendar:" + event_id, outcome)
        record("google_calendar_event_created", "Calendar reminder saved without guests", **outcome,
               reminder_date=day.isoformat())
        return outcome
    except Exception as error:
        record("google_sync_skipped", f"Calendar reminder unavailable ({type(error).__name__})")
        return None


def _approved_draft(db, identifier):
    from src.ledger import Ledger
    from src.preferences import _payload_hash

    ledger = Ledger(db)
    with closing(sqlite3.connect(db)) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute("SELECT * FROM pending_approvals WHERE id=? AND status='APPROVED' "
                                 "AND action_type='gmail_draft'", (identifier,)).fetchone()
    if not row or not row["recipient"] or ledger.vendor_support_email(row["vendor"]) != row["recipient"]:
        raise GoogleSyncError("Google Drafts requires an approved draft and its trusted vendor address")
    if row["payload_sha256"] and row["payload_sha256"] != _payload_hash(
            row["vendor"], row["action_type"], row["recipient"], row["draft_body"]):
        raise GoogleSyncError("The approved draft changed after approval")
    PolicyEngine(vendor_lookup=ledger.is_vendor_allowed).check_action(
        "save_gmail_draft", vendor=row["vendor"], mailbox=GMAIL_DRAFTS)
    return row


def create_gmail_draft(draft, trace_id, *, db=_DB, trace_dir=Path("traces"), kill_flag=_STOP, emit=None):
    """Accept a local approval ID, then reload the approved MIME fields from SQLite."""
    record = _emit(trace_id, trace_dir, emit)
    if not google_connected():
        record("google_sync_skipped", "Gmail Drafts is disabled or needs authorization")
        return None
    try:
        check_stop(kill_flag)
        row = _approved_draft(db, draft["id"])
        key = sha256(f'{row["message_id"]}|{row["payload_sha256"]}'.encode()).hexdigest()
        effect = "draft:" + key
        if not _remember(db, effect, reserve=True):
            prior = _remember(db, effect)
            record("google_sync_skipped", "Draft already created or awaiting provider verification", **(prior or {}))
            return (prior or {}).get("gmail_draft_id")
        client = GoogleClient("gmail", "v1", kill_flag)
        message = EmailMessage(policy=SMTP)
        message["To"] = row["recipient"]
        message["Subject"] = "Request to review my subscription"
        message["Message-ID"] = f"<{key}@billguard.local>"
        message.set_content(scrub_outbound_text(row["draft_body"])[0])
        payload = {"message": {"raw": urlsafe_b64encode(message.as_bytes()).decode("ascii")}}
        result = client.execute(client.service.users().drafts().create(userId="me", body=payload))
        draft_id = result["id"]
        _remember(db, effect, {"gmail_draft_id": draft_id})
        record("gmail_draft_created", "Approved draft saved without sending", gmail_draft_id=draft_id)
        return draft_id
    except Exception as error:
        # Gmail has no idempotency key for draft creation. An ambiguous request must not be retried blindly.
        record("google_sync_skipped", f"Gmail draft unavailable ({type(error).__name__}); local export retained")
        return None


def main():
    from dotenv import load_dotenv

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--auth", action="store_true", required=True)
    parser.parse_args()
    load_dotenv()
    try:
        authorize_google()
    except GoogleSyncError as error:
        parser.exit(1, f"{error}\n")
    print("Gmail + Calendar Connected")


if __name__ == "__main__":
    main()
