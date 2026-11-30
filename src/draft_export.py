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
    if item["action_type"] != "gmail_draft":
        raise PolicyViolation("INVALID_DRAFT_APPROVAL")
    safe_body, _ = scrub_outbound_text(item["draft_body"])
    message = EmailMessage(policy=SMTP)
    message["To"] = item["recipient"]
    sender = os.getenv("IMAP_USER", "").strip()
    if "@" in sender and not any(char.isspace() for char in sender):
        message["From"] = sender
    message["Date"] = datetime.now(UTC)
    message["X-Unsent"] = "1"
    message["Subject"] = "Request to review my subscription"
    message.set_content(safe_body)
    directory.mkdir(parents=True, exist_ok=True)
    name = f"approval-{namespace}-{item['id']}.eml"
    legacy = directory / f"billguard-{name}"
    target = legacy if legacy.is_file() else directory / f"billgate-{name}"
    with NamedTemporaryFile(dir=directory, delete=False) as temporary:
        temporary.write(message.as_bytes())
    path = Path(temporary.name)
    try:
        path.replace(target)
    finally:
        path.unlink(missing_ok=True)
    return target
