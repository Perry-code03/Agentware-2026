"""Serialize an approved email as a local unsent draft."""

import os
from datetime import UTC, datetime
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path
from tempfile import NamedTemporaryFile

from src.firewall import scrub_outbound_text
from src.policy import PolicyEngine, PolicyViolation


def export_draft(item, directory: Path, namespace: str) -> Path:
    PolicyEngine().check_action("export_approval_draft")
    if item["action_type"] not in {"gmail_draft", "mock_gmail_draft"}:
        raise PolicyViolation("INVALID_DRAFT_APPROVAL")
    safe_body, _ = scrub_outbound_text(item["draft_body"])
    message = EmailMessage(policy=SMTP)
    message["To"] = item["recipient"]
    sandbox = is_mock_draft(item)
    sender = "" if sandbox else os.getenv("IMAP_USER", "").strip()
    if "@" in sender and not any(char.isspace() for char in sender):
        message["From"] = sender
    message["Date"] = datetime.now(UTC)
    message["X-Unsent"] = "1"
    message["Subject"] = "Request to review my subscription"
    message.set_content(safe_body)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"billguard-approval-{namespace}-{item['id']}.eml"
    with NamedTemporaryFile(dir=directory, delete=False) as temporary:
        temporary.write(message.as_bytes())
    path = Path(temporary.name)
    try:
        path.replace(target)
    finally:
        path.unlink(missing_ok=True)
    from src import mock_gmail
    if sandbox:
        mock_gmail.save_mock_draft(
            item["vendor"], item["recipient"], "Request to review my subscription", safe_body
        )
    return target


def is_mock_draft(item) -> bool:
    # Earlier mock approvals used gmail_draft and the fixture Message-ID namespace.
    return item["action_type"] == "mock_gmail_draft" or item["message_id"].startswith("<mock-")
