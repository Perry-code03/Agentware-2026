"""Filesystem-backed inbox and draft mailbox for local testing."""

import os
from collections.abc import Callable
from email import policy
from email.message import EmailMessage
from email.parser import BytesHeaderParser, BytesParser
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from uuid import uuid4
from src.upload import MAX_BILL_BYTES

from src.policy import MAX_EMAILS_PER_RUN, PolicyEngine
from src.schemas import RawEmail


mailbox_lock = RLock()


def mailbox(name: str) -> Path:
    return Path(os.getenv("MOCK_MAIL_DIR") or "mock_mail") / name


def write_file(path: Path, content: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(content)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def _messages(name: str) -> list[Path]:
    return sorted(path for path in mailbox(name).glob("*.eml")
                  if path.is_file() and not path.is_symlink())


def _marker(path: Path) -> Path:
    return path.with_suffix(".seen")


def _headers(path: Path):
    with path.open("rb") as stream:
        return BytesHeaderParser(policy=policy.default).parse(stream)


def has_unseen_mock() -> bool:
    return any(not _marker(path).exists() for path in _messages("INBOX"))


def fetch_unread_mock_emails(
    limit: int = MAX_EMAILS_PER_RUN, *, is_processed: Callable[[str], bool] | None = None,
) -> list[RawEmail]:
    from src.watcher import parse_mailbox_email

    PolicyEngine().check_action("fetch_unread_bills_imap")
    result = []
    for path in _messages("INBOX"):
        if len(result) >= min(limit, MAX_EMAILS_PER_RUN):
            break
        if _marker(path).exists():
            continue
        with path.open("rb") as stream:
            content = stream.read(MAX_BILL_BYTES * 2 + 1)
        email = parse_mailbox_email(content)
        if is_processed and is_processed(email.message_id):
            write_file(_marker(path), b"")
        else:
            result.append(email)
    return result


def sync_seen(is_processed: Callable[[str], bool]) -> None:
    for path in _messages("INBOX"):
        if _marker(path).exists():
            continue
        identifier = str(_headers(path).get("Message-ID", "")).strip()
        if identifier and is_processed(identifier):
            write_file(_marker(path), b"")


def save_mock_draft(to_email: str, subject: str, body: str) -> Path:
    """Persist an already authorized and scrubbed draft."""
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = "billguard@example.invalid"
    message["To"] = to_email
    message["Subject"] = subject
    message.set_content(body)
    return write_file(mailbox("Drafts") / f"{uuid4().hex}.eml", message.as_bytes())


def inject_test_email(kind: str) -> tuple[Path, Path]:
    from scripts.test_bill_generator import generate_bill

    PolicyEngine().check_action("inject_test_email")
    message, content = generate_bill(kind)
    filename = next(message.iter_attachments()).get_filename()
    with mailbox_lock:
        pdf = write_file(mailbox("INBOX") / filename, content)
        eml = write_file(pdf.with_suffix(".eml"), message.as_bytes())
    return eml, pdf


def list_mock_mail() -> dict[str, list[dict]]:
    with mailbox_lock:
        return _list_mock_mail()


def _list_mock_mail() -> dict[str, list[dict]]:
    result = {"inbox": [], "drafts": []}
    for folder, key in (("INBOX", "inbox"), ("Drafts", "drafts")):
        for path in sorted(_messages(folder), key=lambda item: item.stat().st_mtime_ns, reverse=True):
            with path.open("rb") as stream:
                content = stream.read(MAX_BILL_BYTES * 2)
            headers = BytesParser(policy=policy.default).parsebytes(content)
            item = {
                "filename": path.name, "message_id": str(headers.get("Message-ID", "")),
                "subject": str(headers.get("Subject", "")),
                "status": ("SEEN" if _marker(path).exists() else "UNSEEN")
                if key == "inbox" else "DRAFT",
            }
            if key == "inbox":
                item["sender"] = str(headers.get("From", ""))
                item["pdf_filenames"] = [
                    part.get_filename() for part in headers.iter_attachments()
                    if part.get_content_type() == "application/pdf" and part.get_filename()
                ]
            else:
                body = headers.get_body(preferencelist=("plain",))
                item["recipient"] = str(headers.get("To", ""))
                item["body"] = body.get_content(errors="replace") if body else ""
            result[key].append(item)
    return result
