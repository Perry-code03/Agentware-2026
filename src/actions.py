"""Policy-gated draft, calendar, and phone notification actions with egress scrubbing."""

import imaplib
import json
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
from src.config import load_dotenv

from src.firewall import scrub_outbound_text
from src.policy import GMAIL_DRAFTS, PolicyEngine, PolicyViolation
from src.schemas import BillRecord


def vendor_contacts() -> dict[str, str]:
    """Read trusted vendor-to-recipient bindings from local configuration."""
    load_dotenv()
    contacts = json.loads(os.getenv("BILLGUARD_VENDOR_CONTACTS") or "{}")
    if not isinstance(contacts, dict) or any(
        not isinstance(address, str) or "@" not in address
        or any(character.isspace() or character in ",;<>" for character in address)
        for address in contacts.values()
    ):
        raise ValueError("BILLGUARD_VENDOR_CONTACTS must map vendors to single email addresses")
    merged = {name.strip().casefold(): address for name, address in contacts.items()}
    from src import mock_gmail
    if mock_gmail.is_mock_mode():
        merged["airnet fiber broadband"] = "billing@airnet.example.invalid"
        merged["streamplus entertainment"] = "billing@streamplus.example.invalid"
        merged["cloudvault storage"] = "receipts@cloudvault.example.invalid"
    return merged


def save_gmail_draft(
    to_email: str, subject: str, body: str, *, vendor: str | None = None
) -> bool:
    """Store a scrubbed MIME message in Gmail Drafts when the vendor address is trusted."""
    contacts = vendor_contacts()
    if vendor is None:
        vendor = next((name for name, address in contacts.items() if address == to_email), "")
    PolicyEngine(contacts).check_action("save_gmail_draft", vendor=vendor, mailbox=GMAIL_DRAFTS)
    if contacts.get(vendor.strip().casefold()) != to_email:
        raise PolicyViolation("VENDOR_RECIPIENT_MISMATCH")
    host, user, password = (os.getenv(key) for key in ("IMAP_HOST", "IMAP_USER", "IMAP_APP_PASSWORD"))
    from src import mock_gmail
    if mock_gmail.is_mock_mode() or not all((host, user, password)):
        return False

    safe_subject, _ = scrub_outbound_text(subject)
    safe_body, _ = scrub_outbound_text(body)
    message = EmailMessage(policy=SMTP)
    message["From"] = user
    message["To"] = to_email
    message["Subject"] = safe_subject
    message.set_content(safe_body)
    with imaplib.IMAP4_SSL(host, port=int(os.getenv("IMAP_PORT", "993")),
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


def create_ics_reminder(bill: BillRecord, *, directory: Path = Path("reminders")) -> Path | None:
    """Create an all-day deadline event with an alarm 48 hours earlier."""
    PolicyEngine().check_action("create_ics_reminder")
    deadline = (bill.trial_end_date if bill.is_free_trial else None) or bill.renewal_date
    if deadline is None:
        return None
    label = "trial ends" if bill.is_free_trial and bill.trial_end_date else "renewal due"
    token = sha256(f"{bill.vendor.casefold()}|{label}|{deadline}".encode()).hexdigest()[:24]
    title = _escape_ics(f"{bill.vendor}: {label}")
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//BillGuard//Bill Reminders//EN",
        "BEGIN:VEVENT", f"UID:{token}@billguard.local",
        f"DTSTAMP:{datetime.now(UTC):%Y%m%dT%H%M%SZ}",
        f"DTSTART;VALUE=DATE:{deadline:%Y%m%d}", f"SUMMARY:{title}",
        "BEGIN:VALARM", "ACTION:DISPLAY", "TRIGGER:-PT48H", f"DESCRIPTION:{title}",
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
    """Send a scrubbed notification to the configured Discord or Telegram destination."""
    PolicyEngine().check_action("send_webhook_alert")
    load_dotenv()
    safe_summary, _ = scrub_outbound_text(summary)
    discord = os.getenv("DISCORD_WEBHOOK_URL")
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if discord:
        address = urlsplit(discord)
        if (address.scheme != "https" or address.netloc not in {"discord.com", "discordapp.com"}
                or not address.path.startswith("/api/webhooks/")):
            raise ValueError("Invalid Discord webhook URL")
        url = discord
        payload = {"content": safe_summary[:2000], "allowed_mentions": {"parse": []}}
    elif token and chat:
        if not token.replace(":", "", 1).replace("_", "").replace("-", "").isalnum():
            raise ValueError("Invalid Telegram bot token")
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {"chat_id": chat, "text": safe_summary[:4096]}
    else:
        return False
    try:
        response = httpx.post(url, json=payload, timeout=10)
        response.raise_for_status()
    except httpx.HTTPError:
        raise RuntimeError("Webhook delivery failed") from None
    return True
