"""Policy-gated draft, calendar, and phone notification actions with egress scrubbing."""

import imaplib
import os
import ssl
from datetime import UTC, datetime
from email.message import EmailMessage
from email.policy import SMTP
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv

from src.firewall import scrub_outbound_text
from src.policy import GMAIL_DRAFTS, PolicyEngine, PolicyViolation
from src.reminder_schedule import reminder_schedule, reminder_skipped
from src.schemas import BillRecord
from src.vendor_store import VendorStore, parse_vendor_contacts
from src.watcher import imap_configured, imap_settings, mail_mode


def vendor_contacts() -> dict[str, str]:
    """Read trusted vendor-to-recipient bindings from local configuration."""
    load_dotenv()
    return parse_vendor_contacts(os.getenv("BILLGUARD_VENDOR_CONTACTS"))


def save_gmail_draft(
    to_email: str, subject: str, body: str, *, vendor: str | None = None,
    vendors: VendorStore | None = None
) -> bool:
    """Store a scrubbed MIME message in Gmail Drafts when the vendor address is trusted."""
    if vendors and vendor:
        policy = PolicyEngine(vendor_lookup=vendors.is_vendor_allowed)
        recipient = vendors.vendor_support_email(vendor)
    else:
        contacts = vendor_contacts()
        vendor = vendor or next((name for name, address in contacts.items() if address == to_email), "")
        policy = PolicyEngine(contacts)
        recipient = contacts.get(vendor.strip().casefold())
    policy.check_action("save_gmail_draft", vendor=vendor, mailbox=GMAIL_DRAFTS)
    if not recipient or recipient != to_email:
        raise PolicyViolation("VENDOR_RECIPIENT_MISMATCH")
    safe_subject, _ = scrub_outbound_text(subject)
    safe_body, _ = scrub_outbound_text(body)
    mode = mail_mode()
    if mode == "real":
        # OAuth drafts require a persisted approval and are handled by google_sync.
        return False
    if mode == "mock":
        from src.mock_mail import save_mock_draft

        save_mock_draft(to_email, safe_subject, safe_body)
        return True
    settings = imap_settings()
    host, user, password = (settings[key] for key in ("IMAP_HOST", "IMAP_USER", "IMAP_APP_PASSWORD"))
    if not imap_configured():
        return False
    message = EmailMessage(policy=SMTP)
    message["From"] = user
    message["To"] = to_email
    message["Subject"] = safe_subject
    message.set_content(safe_body)
    with imaplib.IMAP4_SSL(host, port=int(settings["IMAP_PORT"] or "993"),
                           ssl_context=ssl.create_default_context(), timeout=15) as client:
        client.login(user, password)
        status, _ = client.append(GMAIL_DRAFTS, r"(\Draft)", None, message.as_bytes())
        if status != "OK":
            raise RuntimeError("Gmail draft append failed")
    return True


def _escape_ics(value: str) -> str:
    return (value.replace("\\", "\\\\").replace("\r\n", "\n").replace("\r", "\n")
            .replace("\n", "\\n").replace(";", "\\;").replace(",", "\\,"))


def _fold_ics(line: str) -> str:
    folded = []
    part = ""
    size = 0
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > 75:
            folded.append(part)
            part, size = " ", 1
        part += char
        size += width
    return "\r\n".join([*folded, part])


def create_ics_reminder(
    bill: BillRecord, *, directory: Path = Path("reminders"), online_alternative: bool = False,
) -> Path | None:
    """Create a deadline event with an alarm on the scheduled reminder date."""
    PolicyEngine().check_action("create_ics_reminder")
    if reminder_skipped(bill, online_alternative) or not (schedule := reminder_schedule(bill)):
        return None
    deadline, day, summary = schedule
    token = sha256(f"{bill.vendor.casefold()}|{bill.is_free_trial}|{deadline}|{day}".encode()).hexdigest()[:24]
    title = _escape_ics(summary)
    alarm = "-PT48H" if day != deadline else "PT0S"
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//BillGate//Bill Reminders//EN",
        "BEGIN:VEVENT", f"UID:{token}@billguard.local",
        f"DTSTAMP:{datetime.now(UTC):%Y%m%dT%H%M%SZ}",
        f"DTSTART;VALUE=DATE:{deadline:%Y%m%d}", f"SUMMARY:{title}",
        "BEGIN:VALARM", "ACTION:DISPLAY", f"TRIGGER:{alarm}", f"DESCRIPTION:{title}",
        "END:VALARM", "END:VEVENT", "END:VCALENDAR",
    ]
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{deadline}-{token}.ics"
    if not path.exists():
        with NamedTemporaryFile(dir=directory, delete=False) as output:
            temporary = Path(output.name)
            try:
                output.write(("\r\n".join(map(_fold_ics, lines)) + "\r\n").encode("utf-8"))
                output.close()
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
    return path


def send_webhook_alert(summary: str) -> bool:
    """Send a scrubbed notification to the configured Discord destination."""
    PolicyEngine().check_action("send_webhook_alert")
    load_dotenv()
    safe_summary, _ = scrub_outbound_text(summary)
    discord = os.getenv("DISCORD_WEBHOOK_URL")
    if not discord:
        return False
    address = urlsplit(discord)
    if (address.scheme != "https" or address.netloc not in {"discord.com", "discordapp.com"}
            or not address.path.startswith("/api/webhooks/")):
        raise ValueError("Invalid Discord webhook URL")
    payload = {"content": safe_summary[:2000], "allowed_mentions": {"parse": []}}
    try:
        response = httpx.post(discord, json=payload, timeout=10)
        response.raise_for_status()
    except httpx.HTTPError:
        raise RuntimeError("Webhook delivery failed") from None
    return True
