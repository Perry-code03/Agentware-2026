"""Parse invoice amounts without treating a decimal comma as a thousands mark."""

from decimal import Decimal, InvalidOperation

AMOUNT = r"\d+(?:[.,]\d+)*"


def parse_decimal(value: str) -> Decimal:
    if "," in value and "." in value:
        decimal, grouping = (",", ".") if value.rfind(",") > value.rfind(".") else (".", ",")
        value = value.replace(grouping, "").replace(decimal, ".")
    elif "," in value:
        whole, _, fraction = value.rpartition(",")
        if len(fraction) in (1, 2):
            value = whole.replace(",", "") + "." + fraction
        else:
            value = value.replace(",", "")
    try:
        return Decimal(value)
    except InvalidOperation:
        raise ValueError("Unreadable monetary amount") from None


def parse_amount(value: str) -> float:
    return float(parse_decimal(value))
