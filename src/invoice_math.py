"""Check supported invoice components against their declared total."""

import re
from decimal import Decimal

from src.money import AMOUNT, parse_amount

CURRENCY_CODE = r"(?:\b(?:INR|USD|GBP|EUR|AUD|CAD|SGD|JPY|CHF|AED|NZD|MXN|NOK|SEK|DKK|PLN|CZK|ZAR)\b|₹|\$|£|€)"
CURRENCIES = {"₹": "INR", "$": "USD", "£": "GBP", "€": "EUR"}
_CENT = Decimal("0.01")


def _labeled_amounts(text: str, label: str, line_start: bool = False):
    amount = rf"(?:(?P<currency>{CURRENCY_CODE})\s*(?P<price>{AMOUNT})|(?P<after>{AMOUNT})\s*(?P<suffix>{CURRENCY_CODE}))"
    start = r"^[ \t]*" if line_start else r"\b"
    for match in re.finditer(rf"{start}{label}[\s.:–-]*{amount}", text, re.I | re.M):
        symbol = match["currency"] or match["suffix"]
        yield Decimal(str(parse_amount(match["price"] or match["after"]))), CURRENCIES.get(symbol, symbol.upper())


def labeled_money(text: str, label: str, *, line_start: bool = False) -> tuple[Decimal, str] | None:
    return next(_labeled_amounts(text, label, line_start), None)


def audit_bill_math(text, bill) -> list[str]:
    subtotal = labeled_money(text, "Subtotal")
    if subtotal is None and bill.subtotal is None:
        return []
    subtotal = subtotal or (Decimal(str(bill.subtotal)), bill.currency)
    tax = labeled_money(text, r"(?:VAT|GST|Tax)(?:\s+at\s+\d+(?:\.\d+)?%)?")
    tax = tax or (Decimal(str(bill.tax_amount or 0)), bill.currency)
    components = [
        ("Subtotal", [subtotal], 1),
        ("Tax", [tax], 1),
        ("Discount", _labeled_amounts(text, r"(?:Discount|Credit applied)"), -1),
        ("Fee", _labeled_amounts(text, r"(?:Service fee|Late fee|Delivery fee)"), 1),
    ]
    expected = Decimal(0)
    for name, charges, multiplier in components:
        for amount, currency in charges:
            if currency != bill.currency:
                return [f"{name} uses {currency} but the bill total uses {bill.currency}."]
            expected += multiplier * amount
    stated = Decimal(str(bill.amount)).quantize(_CENT)
    expected = expected.quantize(_CENT)
    if abs(expected - stated) <= Decimal("0.02"):
        return []
    return [f"Declared total {bill.currency} {stated:,.2f} differs from reconciled total "
            f"{bill.currency} {expected:,.2f} by {bill.currency} {abs(stated - expected):,.2f}."]
