"""Multi-currency reference FX conversion and billing-cycle monthly normalization."""

import os
from decimal import Decimal

# Reference FX rates to INR (approximate Nov 2026 baselines for budget cap normalization)
_TO_INR: dict[str, Decimal] = {
    "INR": Decimal("1.00"),
    "USD": Decimal("84.50"),
    "GBP": Decimal("107.00"),
    "EUR": Decimal("90.50"),
    "AED": Decimal("23.00"),
    "SGD": Decimal("63.00"),
    "CAD": Decimal("61.00"),
    "AUD": Decimal("55.50"),
}

_CYCLE_TO_ANNUAL: dict[str, Decimal] = {
    "monthly": Decimal("12"),
    "annual": Decimal("1"),
    "annually": Decimal("1"),
    "yearly": Decimal("1"),
    "quarterly": Decimal("4"),
    "weekly": Decimal("52"),
}


def home_currency() -> str:
    return os.getenv("BILLGUARD_HOME_CURRENCY", "INR").strip().upper() or "INR"


def monthly_amount(amount: float, billing_cycle: str) -> Decimal | None:
    """Convert any supported billing cycle amount to its monthly equivalent."""
    factor = _CYCLE_TO_ANNUAL.get((billing_cycle or "monthly").strip().casefold())
    if factor is None:
        return None
    return (Decimal(str(amount)) * factor / Decimal("12")).quantize(Decimal("0.01"))


def convert_amount(amount: float | Decimal, from_currency: str, to_currency: str | None = None) -> Decimal | None:
    """Convert an amount between supported currencies using reference FX rates."""
    src = (from_currency or "INR").strip().upper()
    dst = (to_currency or home_currency()).strip().upper()
    if src == dst:
        return Decimal(str(amount)).quantize(Decimal("0.01"))
    if src not in _TO_INR or dst not in _TO_INR:
        return None
    in_inr = Decimal(str(amount)) * _TO_INR[src]
    return (in_inr / _TO_INR[dst]).quantize(Decimal("0.01"))


def normalized_monthly_burn(burn_by_currency: dict[str, dict[str, float]], target_currency: str | None = None) -> dict:
    """Sum multi-currency monthly burn into a single home-currency total for budget cap checks."""
    target = (target_currency or home_currency()).strip().upper()
    total = Decimal("0.00")
    unconverted: list[str] = []
    for currency, values in (burn_by_currency or {}).items():
        monthly = values.get("monthly", 0)
        converted = convert_amount(monthly, currency, target)
        if converted is None:
            unconverted.append(currency)
        else:
            total += converted
    return {
        "currency": target,
        "monthly_total": float(total.quantize(Decimal("0.01"))),
        "annual_total": float((total * Decimal("12")).quantize(Decimal("0.01"))),
        "unconverted_currencies": unconverted,
    }
