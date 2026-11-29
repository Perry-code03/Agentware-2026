"""Fixed vs. metered utility classification and unit-rate extraction."""

import re

_METERED_KEYWORDS = (
    "electricity", "electric", "power", "water", "gas", "sewer", "kwh",
    "meter reading", "units consumed", "standing charge", "tariff", "utility",
)

_UNIT_RATE_PATTERNS = (
    re.compile(r"(?P<rate>\d+(?:\.\d+)?)\s*p\s*/\s*kwh\b", re.IGNORECASE),
    re.compile(r"(?:₹|INR|Rs\.?|£|GBP|\$|USD|€|EUR)\s*(?P<rate>\d+(?:\.\d+)?)\s*(?:/|per\s+)(?:kwh|unit|m3|therm)\b", re.IGNORECASE),
    re.compile(r"unit\s+rate[\s:.-]*(?:₹|INR|£|\$|€)?\s*(?P<rate>\d+(?:\.\d+)?)", re.IGNORECASE),
)


def is_metered_utility(vendor: str, plan_name: str | None = None, text: str = "") -> bool:
    """Return True when the bill represents a usage-metered utility rather than a fixed plan."""
    blob = f"{vendor} {plan_name or ''} {text[:1200]}".casefold()
    return any(word in blob for word in _METERED_KEYWORDS)


def extract_unit_rate(text: str) -> float | None:
    """Extract the numeric unit tariff rate (e.g., 24.5 from '24.5p/kWh') if present."""
    for pattern in _UNIT_RATE_PATTERNS:
        match = pattern.search(text or "")
        if match:
            try:
                return float(match.group("rate"))
            except ValueError:
                continue
    return None
