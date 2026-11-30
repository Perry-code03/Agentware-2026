"""Exercise the selectable invoice as read by the local billing pipeline."""

from datetime import date
from decimal import Decimal
from io import BytesIO

from pypdf import PdfReader

from src.invoice_math import audit_bill_math
from src.local_extraction import extract_local


def invoice(**changes):
    from scripts.invoice_pdf import render_invoice

    fields = dict(vendor="Lumen Fiber", support="care@lumen.example.invalid", code="LUM",
                  plan="Fiber 300 (Home)", city="Pune", amount=Decimal("1234.56"),
                  invoice_no="LUM-2026-0068", issued=date(2026, 11, 30), due=date(2026, 12, 14))
    document = PdfReader(BytesIO(render_invoice(**(fields | changes))))
    assert len(document.pages) == 1
    return document, document.pages[0].extract_text()


def test_itemized_invoice_round_trips_through_local_extraction_and_tax_audit():
    _, text = invoice(previous_amount=Decimal("999.00"))

    bill = extract_local(text)
    assert (bill.vendor, bill.plan_name, bill.city) == ("Lumen Fiber", "Fiber 300 (Home)", "Pune")
    assert bill.support_email == "care@lumen.example.invalid"
    assert (bill.invoice_date, bill.renewal_date) == (date(2026, 11, 30), date(2026, 12, 14))
    assert (bill.amount, bill.subtotal, bill.tax_amount) == (1234.56, 1046.24, 188.32)
    assert (bill.currency, bill.billing_cycle, bill.is_free_trial) == ("INR", "monthly", False)
    assert audit_bill_math(text, bill) == []
    assert "Invoice No: LUM-2026-0068" in text.splitlines()
    assert "Previous cycle: INR 999.00" in text
    assert "Sample Tax ID:" in text.split("Tax invoice", 1)[0]
    assert "Total Amount Due: INR 1,234.56" in text
    for field in ("Description", "Billing Period", "Qty", "Amount", "Account", "GST at 18%"):
        assert field in text


def test_trial_shows_zero_now_but_reconciles_future_recurring_price():
    _, text = invoice(amount=Decimal("499.00"), due=date(2026, 12, 3), trial_days=7)

    bill = extract_local(text)
    assert bill.is_free_trial
    assert bill.renewal_date == bill.trial_end_date == date(2026, 12, 3)
    assert "Trial Start Date: 2026-11-26" in text
    assert "Payable today: INR 0.00" in text
    assert "Auto-Charge: INR 499.00" in text
    assert (bill.amount, bill.subtotal, bill.tax_amount) == (499, 422.88, 76.12)
    assert audit_bill_math(text, bill) == []


def test_security_note_survives_as_plain_selectable_multiline_text():
    note = "Statement reference (DEMO): A\\B.\nReview copy at https://billing.example.invalid/fixture."
    document, text = invoice(security_note=note)

    assert all(line in text.splitlines() for line in note.splitlines())
    assert "/Annots" not in document.pages[0]
    assert "/OpenAction" not in document.root_object
