"""Extract explicitly labeled invoice fields without a model."""

import re
from datetime import date

from src.invoice_math import CURRENCIES as _CURRENCY_MAP, CURRENCY_CODE as _CURRENCY_CODE, labeled_money
from src.money import AMOUNT, parse_amount
from src.schemas import BillRecord


def extract_local(text: str) -> BillRecord:
    def field(label: str) -> str | None:
        match = re.search(rf"^{label}:[ \t]*([^\r\n]+)", text, re.I | re.M)
        return match[1].strip() if match else None

    def labeled_date(label: str) -> date | None:
        iso = r"(\d{4})\s*-\s*(\d{2})\s*-\s*(\d{2})\b"
        match = re.search(rf"^{label}[ \t]*:\s*{iso}", text, re.I | re.M)
        if not match:
            return None
        try:
            return date(*(int(part) for part in match.groups()))
        except ValueError as error:
            raise ValueError(f"Invalid invoice date: {error}") from None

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

    due = labeled_date(r"(?:Renewal\s*/\s*Due|Due|Renewal)\s+Date")
    trial = labeled_date(r"(?:Free\s+)?Trial\s+End(?:\s*/\s*Auto[-\s]*Charge)?\s+Date")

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
            r"(?:post[-\s]+trial\s+)?(?:auto[-\s]*charge|amount\s+after\s+(?:the\s+)?trial)\s*:\s*",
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
        plan_name=field("Plan Name"),
        amount=parse_amount(match["price"] or match["after"]),
        currency=currency,
        billing_cycle=cycle.split(" (", 1)[0].casefold(),
        renewal_date=due,
        is_free_trial=trial is not None,
        trial_end_date=trial,
        support_email=support[0] if support else None,
        subtotal=float(subtotal_found[0]) if subtotal_found else None,
        tax_amount=float(tax_found[0]) if tax_found else None,
    )
