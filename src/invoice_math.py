"""Check supported invoice components against their declared total, including balances & credits."""

import re
from decimal import Decimal

from src.money import AMOUNT, parse_amount

CURRENCY_CODE = r"(?:\b(?:INR|USD|GBP|EUR|AUD|CAD|SGD|JPY|CHF|AED|NZD|MXN|NOK|SEK|DKK|PLN|CZK|ZAR)\b|₹|\$|£|€)"
CURRENCIES = {"₹": "INR", "$": "USD", "£": "GBP", "€": "EUR"}
_CENT = Decimal("0.01")


def labeled_money(text: str, label: str) -> tuple[Decimal, str] | None:
    amount = rf"(?:(?P<currency>{CURRENCY_CODE})\s*(?P<price>{AMOUNT})|(?P<after>{AMOUNT})\s*(?P<suffix>{CURRENCY_CODE}))"
    match = re.search(rf"\b{label}[\s.:–-]*{amount}", text, re.I)
    if not match:
        return None
    symbol = match["currency"] or match["suffix"]
    return Decimal(str(parse_amount(match["price"] or match["after"]))), CURRENCIES.get(symbol, symbol.upper())


def audit_bill_math(text, bill) -> list[str]:
    lines = [
        ("subtotal", labeled_money(text, "Subtotal"), bill.subtotal, 1),
        ("tax", labeled_money(text, r"(?:VAT|GST|Tax)(?:\s+at\s+\d+(?:\.\d+)?%)?"), bill.tax_amount, 1),
        ("previous balance", labeled_money(text, r"(?:Previous\s+Balance|Opening\s+Balance|Balance\s+Brought\s+Forward|Arrears)"), None, 1),
        ("discount", labeled_money(text, r"(?:Discount|Credit\s+applied|Credit\s+Note|Promo\s+Credit)"), None, -1),
        ("payment", labeled_money(text, r"(?:Payments?\s+Received|Amount\s+Paid)"), None, -1),
        ("fee", labeled_money(text, r"(?:Service\s+fee|Late\s+fee|Delivery\s+fee|Standing\s+fee)"), None, 1),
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
