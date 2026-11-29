"""Read or unlock invoice PDFs in memory."""

import os
from io import BytesIO

from pypdf import PdfReader


def pdf_text(content: bytes) -> str:
    reader = PdfReader(BytesIO(content))
    return pdf_content(reader)[0]


def _decrypt_pdf_server_side(reader: PdfReader) -> bool:
    """Decrypt password-protected PDFs in memory using server-side .env passwords (LLM blindfolded)."""
    if not getattr(reader, "is_encrypted", False):
        return False
    raw = os.getenv("BILLGUARD_PDF_PASSWORDS", "").strip()
    passwords = [item.strip() for item in raw.split(",") if item.strip()] if raw else []
    for pw in passwords:
        try:
            if reader.decrypt(pw):
                return True
        except Exception:
            continue
    raise ValueError("PDF is password-protected. Add the password to BILLGUARD_PDF_PASSWORDS in .env.")


def pdf_content(reader: PdfReader) -> tuple[str, bool]:
    _decrypt_pdf_server_side(reader)
    if len(reader.pages) > 100:
        raise ValueError("Bill PDF exceeds 100 pages")
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    if len("".join(text.split())) >= 40:
        return text, False
    has_content = any(page.get_contents() is not None for page in reader.pages)
    return text, has_content
