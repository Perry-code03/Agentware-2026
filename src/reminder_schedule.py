"""Shared calendar eligibility, titles, and dates."""

from datetime import date, timedelta
from urllib.parse import urlsplit

from src.egress import scrub_outbound_text
from src.schemas import BillRecord

CHEAPER_ALTERNATIVE_FOUND = "cheaper_alternative_found"
CALENDAR_SKIPPED = "Skipped (cheaper alternative found)"


def valid_offer_url(url: str) -> bool:
    try:
        address = urlsplit(url)
        return bool(address.scheme == "https" and not any(c.isspace() for c in url)
                    and address.hostname and address.username is None and address.password is None)
    except ValueError:
        return False


def online_offer(source: str | None, url: str) -> bool:
    return bool(source and source != "sandbox_fallback" and valid_offer_url(url))


def reminder_skipped(bill: BillRecord, online_alternative: bool) -> bool:
    return online_alternative and not bill.is_free_trial


def reminder_schedule(bill: BillRecord) -> tuple[date, date, str] | None:
    due = (bill.trial_end_date if bill.is_free_trial else None) or bill.renewal_date
    if due is None or (bill.amount == 0 and not bill.is_free_trial):
        return None
    same_day = bill.is_free_trial and 0 <= (due - date.today()).days <= 1
    day = due if same_day else due - timedelta(days=2)
    action = "Cancel Trial" if bill.is_free_trial else "Pay Bill"
    vendor = scrub_outbound_text(bill.vendor)[0][:120]
    return due, day, f"BillGate: {action} — {vendor} ({bill.currency}{bill.amount:,.2f})"
