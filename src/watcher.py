"""Read bills from Gmail or load them from local files."""

import imaplib
import os
import ssl
from collections.abc import Callable
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from dotenv import load_dotenv
from pypdf import PdfReader

from src.policy import MAX_EMAILS_PER_RUN, PolicyEngine
from src.schemas import RawEmail
from src.upload import BILL_TYPES, IMAGE_TYPES, check_upload


def _pdf_text(content: bytes) -> str:
    reader = PdfReader(BytesIO(content))
    return _pdf_content(reader)[0]


def _pdf_content(reader: PdfReader) -> tuple[str, bool]:
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    if len("".join(text.split())) >= 40:
        return text, False
    has_content = any(page.get_contents() is not None for page in reader.pages)
    return text, has_content


def _parse_email(content: bytes) -> RawEmail:
    message: EmailMessage = BytesParser(policy=policy.default).parsebytes(content)
    body = message.get_body(preferencelist=("plain", "html"))
    attachments = [
        _pdf_text(part.get_payload(decode=True))
        for part in message.iter_attachments()
        if part.get_content_type() == "application/pdf"
        or (part.get_filename() or "").lower().endswith(".pdf")
    ]
    return RawEmail(
        message_id=str(message.get("Message-ID", "")).strip() or _file_id(content),
        sender=str(message.get("From", "")),
        subject=str(message.get("Subject", "")),
        body=body.get_content(errors="replace") if body else "",
        attachment_text="\n".join(attachments),
        is_html=body is not None and body.get_content_type() == "text/html",
    )


def _file_id(content: bytes) -> str:
    return f"sha256:{sha256(content).hexdigest()}"


def load_local_file(path: str | Path) -> RawEmail:
    """Read bill text or mark an image or scanned PDF for vision."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in BILL_TYPES:
        raise ValueError("Supported bill files: PDF, EML, TXT, JPEG, PNG, and WebP")
    PolicyEngine().check_action("load_local_file")
    content = path.read_bytes()
    if suffix == ".eml":
        return _parse_email(content)
    if suffix == ".pdf":
        body, scan = _pdf_content(PdfReader(BytesIO(content)))
    elif suffix in IMAGE_TYPES:
        check_upload(path)
        body, scan = "", True
    else:
        body, scan = content.decode("utf-8-sig"), False
    return RawEmail(message_id=_file_id(content), sender="", subject=path.name,
                    body=body, vision_path=path if scan else None)


def _require_ok(status: str, operation: str) -> None:
    if status != "OK":
        raise RuntimeError(f"IMAP {operation} failed")


def fetch_unread_bills_imap(
    *, is_processed: Callable[[str], bool] | None = None
) -> list[RawEmail]:
    """Fetch up to the run limit from Gmail without marking messages as read."""
    PolicyEngine().check_action("fetch_unread_bills_imap")
    load_dotenv()
    host = os.getenv("IMAP_HOST")
    port = int(os.getenv("IMAP_PORT", "993"))
    user = os.getenv("IMAP_USER")
    password = os.getenv("IMAP_APP_PASSWORD")
    if not host or not user or not password:
        raise RuntimeError("Set IMAP_HOST, IMAP_USER, and IMAP_APP_PASSWORD before fetching bills")

    bills = []
    with imaplib.IMAP4_SSL(host, port=port, ssl_context=ssl.create_default_context(), timeout=30) as connection:
        connection.login(user, password)
        status, _ = connection.select("INBOX", readonly=True)
        _require_ok(status, "select")
        status, results = connection.uid("SEARCH", None, "UNSEEN")
        _require_ok(status, "search")
        for uid in (results[0] or b"").split():
            if is_processed:
                header = _fetch_bytes(connection, uid, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
                message_id = str(BytesParser(policy=policy.default).parsebytes(header).get("Message-ID", "")).strip()
                if message_id and is_processed(message_id):
                    continue
            bill = _parse_email(_fetch_bytes(connection, uid, "(BODY.PEEK[])"))
            if is_processed and is_processed(bill.message_id):
                continue
            bills.append(bill)
            if len(bills) == MAX_EMAILS_PER_RUN:
                break
    return bills


def _fetch_bytes(connection: imaplib.IMAP4_SSL, uid: bytes, parts_query: str) -> bytes:
    status, parts = connection.uid("FETCH", uid, parts_query)
    _require_ok(status, "fetch")
    content = next((part[1] for part in parts if isinstance(part, tuple)), None)
    if not isinstance(content, bytes):
        raise RuntimeError("IMAP fetch returned no email data")
    return content
