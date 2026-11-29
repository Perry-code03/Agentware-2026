"""Shared mappings and signature checks for bill uploads."""

from pathlib import Path

MAX_BILL_BYTES = 15 * 1024 * 1024
IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
BILL_TYPES = {
    **IMAGE_TYPES,
    ".pdf": "application/pdf",
    ".eml": "message/rfc822",
    ".txt": "text/plain",
    ".html": "text/html",
    ".htm": "text/html",
    ".csv": "text/csv",
}


def check_upload(path: Path) -> None:
    with path.open("rb") as file:
        header = file.read(12)
    suffix = path.suffix.lower()
    signatures = {
        ".pdf": b"%PDF-", ".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff",
        ".png": b"\x89PNG\r\n\x1a\n",
    }
    if suffix in signatures and not header.startswith(signatures[suffix]):
        raise ValueError(f"The attachment is not a {suffix[1:].upper()} file")
    if suffix == ".webp" and not (header.startswith(b"RIFF") and header[8:] == b"WEBP"):
        raise ValueError("The attachment is not a WEBP file")
    if not header:
        raise ValueError("The attachment is empty")
