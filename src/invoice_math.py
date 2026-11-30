"""Check supported invoice components against their declared total."""

import re
from decimal import Decimal

from src.money import AMOUNT, parse_amount

CURRENCY_CODE = r"(?:\b(?:INR|USD|GBP|EUR|AUD|CAD|SGD|JPY|CHF|AED|NZD|MXN|NOK|SEK|DKK|PLN|CZK|ZAR)\b|₹|\$|£|€)"
CURRENCIES = {"₹": "INR", "$": "USD", "£": "GBP", "€": "EUR"}
_CENT = Decimal("0.01")


def labeled_money(text: str, label: str, *, line_start: bool = False) -> tuple[Decimal, str] | None:
    amount = rf"(?:(?P<currency>{CURRENCY_CODE})\s*(?P<price>{AMOUNT})|(?P<after>{AMOUNT})\s*(?P<suffix>{CURRENCY_CODE}))"
    start = r"^[ \t]*" if line_start else r"\b"
    match = re.search(rf"{start}{label}[\s.:–-]*{amount}", text, re.I | re.M)
    if not match:
        return None
    symbol = match["currency"] or match["suffix"]
    return Decimal(str(parse_amount(match["price"] or match["after"]))), CURRENCIES.get(symbol, symbol.upper())


def audit_bill_math(text, bill) -> list[str]:
    lines = [
        ("subtotal", labeled_money(text, "Subtotal"), bill.subtotal, 1),
        ("tax", labeled_money(text, r"(?:VAT|GST|Tax)(?:\s+at\s+\d+(?:\.\d+)?%)?"), bill.tax_amount, 1),
        ("discount", labeled_money(text, r"(?:Discount|Credit applied)"), None, -1),
        ("fee", labeled_money(text, r"(?:Service fee|Late fee|Delivery fee)"), None, 1),
    ]
    if lines[0][1] is None and bill.subtotal is None:
        return []
    expected = Decimal(0)
    for name, observed, fallback, multiplier in lines:
        if observed and observed[1] != bill.currency:
            return [f"{name.title()} uses {observed[1]} but the bill total uses {bill.currency}."]
        amount = observed[0] if observed else Decimal(str(fallback or 0))
        expected += multiplier * amount
    stated = Decimal(str(bill.amount)).quantize(_CENT)
    expected = expected.quantize(_CENT)
    if abs(expected - stated) <= Decimal("0.02"):
        return []
    return [f"Declared total {bill.currency} {stated:,.2f} differs from reconciled total "
            f"{bill.currency} {expected:,.2f} by {bill.currency} {abs(stated - expected):,.2f}."]
