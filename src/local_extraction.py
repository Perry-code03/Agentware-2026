"""Extract explicitly labeled invoice fields without a model."""

import re
from contextlib import closing
from datetime import date
from io import BytesIO
from pathlib import Path

from src.invoice_math import CURRENCIES as _CURRENCY_MAP, CURRENCY_CODE as _CURRENCY_CODE, labeled_money
from src.money import AMOUNT, parse_amount
from src.plan_comparison import invoice_city
from src.schemas import BillRecord


_TRIAL_END = r"(?:Free\s+)?Trial\s+End(?:\s*/\s*Auto[-\s]*Charge)?\s+Date"
_POST_TRIAL_CHARGE = r"(?:post[-\s]+trial\s+auto[-\s]*charge|amount\s+after\s+(?:the\s+)?trial)"


class _UnreadableScan(ValueError):
    """A fixed diagnostic that is safe to include in a trace."""


def scan_with_status(source: Path | bytes) -> tuple[str, str]:
    """Read locally and report only counts, fixed reasons, or exception classes."""
    try:
        from PIL import Image, ImageOps
        from rapidocr_onnxruntime import RapidOCR

        engine = None

        def read_page(image):
            nonlocal engine
            if engine is None:
                engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
            rows, _ = engine(image)
            if not rows:
                raise _UnreadableScan("no text detected")
            if any(not text.strip() or not 0.8 <= float(score) <= 1 for _, text, score in rows):
                raise _UnreadableScan("low-confidence text")
            text = "\n".join(text for _, text, _ in rows)
            if sum(char.isalnum() for char in text) < 12:
                raise _UnreadableScan("insufficient text")
            return text

        is_pdf = source.startswith(b"%PDF-") if isinstance(source, bytes) else source.suffix.lower() == ".pdf"
        if is_pdf:
            import pypdfium2 as pdfium

            with closing(pdfium.PdfDocument(source)) as document:
                if not 1 <= len(document) <= 10:
                    raise _UnreadableScan("PDF must contain 1 to 10 pages")
                pages = []
                for index in range(len(document)):
                    with closing(document[index]) as page:
                        scale = min(2, 2400 / max(page.get_size()))
                        with closing(page.render(scale=scale)) as bitmap:
                            pages.append(read_page(bitmap.to_pil()))
                text = "\n".join(pages)
        else:
            with Image.open(BytesIO(source) if isinstance(source, bytes) else source) as image:
                if image.width * image.height > 40_000_000:
                    raise _UnreadableScan("image exceeds 40 megapixels")
                oriented = ImageOps.exif_transpose(image)
                if oriented.has_transparency_data:
                    rgba = oriented.convert("RGBA")
                    background = Image.new("RGB", rgba.size, "white")
                    background.paste(rgba, mask=rgba.getchannel("A"))
                    oriented = background
                text = read_page(oriented.convert("RGB"))
        return text, f"Local OCR extracted {len(text)} chars"
    except _UnreadableScan as error:
        return "", f"Local OCR: {error}"
    except ImportError as error:
        return "", f"Local OCR dependency unavailable ({type(error).__name__})"
    except Exception as error:
        return "", f"Local OCR failed ({type(error).__name__})"


def local_scan_text(source: Path | bytes) -> str:
    return scan_with_status(source)[0]


def _labeled_date(text: str, label: str) -> date | None:
    iso = r"(\d{4})\s*-\s*(\d{2})\s*-\s*(\d{2})\b"
    match = re.search(rf"^[ \t]*(?:{label})[ \t]*:\s*{iso}", text, re.I | re.M)
    if not match:
        return None
    try:
        return date(*(int(part) for part in match.groups()))
    except ValueError as error:
        raise ValueError(f"Invalid invoice date: {error}") from None


def printed_trial_terms(text: str, currency: str) -> tuple[date, float] | None:
    today = labeled_money(text, r"(?:Amount\s+)?(?:Payable|Due)\s+Today", line_start=True)
    if today != (0, currency):
        return None
    recurring = labeled_money(text, _POST_TRIAL_CHARGE, line_start=True)
    if not recurring or recurring[1] != currency or recurring[0] <= 0:
        return None
    try:
        end = _labeled_date(text, _TRIAL_END)
    except ValueError:
        return None
    return (end, float(recurring[0])) if end else None


def extract_local(text: str) -> BillRecord:
    def field(label: str) -> str | None:
        match = re.search(rf"^{label}:[ \t]*([^\r\n]+)", text, re.I | re.M)
        return match[1].strip() if match else None

    vendor = field("Vendor") or field("Supplier")
    if not vendor:
        # Handle renewal pages like "Your renewal from Marrowby Energy" or "Marrowby Energy is a..."
        from_match = re.search(r"\brenewal\s+from\s+([A-Z][A-Za-z0-9& .-]{2,40})", text)
        if from_match:
            vendor = from_match.group(1).strip()
        else:
            named = re.search(r"\b([A-Z][A-Za-z0-9&-]+(?:\s+[A-Z][A-Za-z0-9&-]+){0,2}\s+(?:Energy|Water|Broadband|Fiber|Fibre|Mobile|Telecom|Insurance))\b", text)
            if named:
                vendor = named.group(1).strip()

    due = _labeled_date(text, r"(?:Renewal\s*/\s*Due|Due|Renewal)\s+Date")
    trial = _labeled_date(text, _TRIAL_END)

    amount_pat = rf"(?:(?P<currency>{_CURRENCY_CODE})\s*(?P<price>{AMOUNT})|(?P<after>{AMOUNT})\s*(?P<suffix>{_CURRENCY_CODE}))"
    labels = (
        r"Total\s+Due(?:\s*\([^)]+\))?[\s.:–-]*",
        r"renew\s+at[\s.:–-]*",
        r"Amount\s+Due[\s.:–-]*",
        r"Standard\s+Variable\s*\(current\)[\s\S]{0,80}?",
    )
    if trial:
        labels = (
            r"will\s+(?:automatically\s+)?be\s+charged\s*",
            rf"(?:{_POST_TRIAL_CHARGE}|auto[-\s]*charge)\s*:\s*",
            r"post[-\s]+trial\s+auto[-\s]*charge\)\s*\d{4}\s*-\s*\d{2}\s*-\s*\d{2}\s*",
            *labels,
        )
    match = None
    for label in labels:
        match = re.search(rf"\b{label}{amount_pat}", text, re.I)
        if match:
            break
    if not vendor or not match:
        raise ValueError("Local extraction needs a Vendor label and a readable amount due")
    symbol = match["currency"] or match["suffix"]
    currency = _CURRENCY_MAP.get(symbol, symbol.upper())
    support = re.search(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", text, re.I)

    cycle = field("Billing Cycle")
    if not cycle:
        if re.search(r"\bquarterly\b", text, re.I):
            cycle = "quarterly"
        elif re.search(r"\bestimated\s+year\b|\bannual\b", text, re.I):
            cycle = "annual"
        else:
            cycle = "monthly"

    subtotal_found = labeled_money(text, r"Subtotal")
    tax_found = labeled_money(text, r"(?:VAT|GST|Tax)(?:\s+at\s+\d+(?:\.\d+)?%)?")

    return BillRecord(
        vendor=vendor,
        plan_name=field(r"(?:Plan Name|Plan)"),
        plan_features=field(r"(?:Plan Features|Plan Tier|Features|Speed|Storage Capacity)"),
        city=invoice_city(text),
        amount=parse_amount(match["price"] or match["after"]),
        currency=currency,
        billing_cycle=cycle.split(" (", 1)[0].casefold(),
        invoice_date=_labeled_date(text, r"(?:Invoice|Billing|Bill|Issue)\s+Date|Date\s+of\s+Issue"),
        renewal_date=due,
        is_free_trial=trial is not None,
        trial_end_date=trial,
        support_email=support[0] if support else None,
        subtotal=float(subtotal_found[0]) if subtotal_found else None,
        tax_amount=float(tax_found[0]) if tax_found else None,
    )
