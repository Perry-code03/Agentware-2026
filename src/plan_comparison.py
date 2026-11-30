"""Classify bills and summarize prices in comparable units."""

import os
import re
from dataclasses import asdict, dataclass
from decimal import Decimal

from src.firewall import sanitize_bill_text, scrub_outbound_text
from src.schemas import BillRecord, CompetitorPlan

DEFAULT_CITY = "Mumbai"
_COUNTRIES = {"INR": "India", "USD": "US", "GBP": "UK", "EUR": "Europe"}
_CATEGORIES = (
    ("gym membership", r"\b(?:gym|fitness|cult\.fit|health club|pilates|yoga)\b"),
    ("insurance", r"\b(?:insurance|insurer|policy premium|health cover)\b"),
    ("VPN", r"\b\w*vpn\b|\bvirtual private network\b"),
    ("cloud storage", r"\b(?:cloud\w*|storage|backup|dropbox|onedrive|icloud)\b"),
    ("mobile postpaid", r"\bpost[- ]?paid\b"),
    ("mobile prepaid", r"\bpre[- ]?paid\b"),
    ("mobile", r"\b(?:mobile|cellular|telecom)\b"),
    ("fiber broadband", r"\b(?:fiber|fibre) (?:broadband|internet)\b|\b(?:ftth|fiber to the home)\b"),
    ("broadband", r"\b(?:broadband|fiber|fibre|internet)\b"),
    ("music streaming", r"\b(?:music|soundstream|spotify|tidal|deezer)\b"),
    ("streaming", r"\b(?:streaming|hotstar|disney|prime video|ott|netflix|entertainment|streamplus)\b"),
    ("SaaS", r"\b(?:saas|software|workspace|microsoft 365|office 365|adobe|notion|slack|zoom)\b"),
    ("energy", r"\b(?:energy|electric|electricity|gas|power|tariff)\b"),
    ("utilities", r"\b(?:water|sewer|waste|utilit(?:y|ies))\b"),
)
_PERIODS = {"monthly": 12, "annual": 1, "annually": 1, "yearly": 1, "quarterly": 4,
            "weekly": 52, "daily": 365, "biweekly": 26, "semiannual": 2}
_PERIOD_ALIASES = {"month": "monthly", "year": "yearly", "quarter": "quarterly", "week": "weekly",
                   "day": "daily", "12 months": "annual", "3 months": "quarterly",
                   "two weeks": "biweekly", "2 weeks": "biweekly", "semi-annual": "semiannual"}
_POSTCODE = re.compile(r"\b(?:\d{5,6}(?:-\d{4})?|[A-Z]\d[A-Z] +\d[A-Z]\d|[A-Z]{1,2}\d[A-Z\d]? +\d[A-Z]{2})\s*$",
                       re.I)
_ADDRESS_COMPONENT = re.compile(r"\b(?:road|street|lane|avenue|floor|building|apt|suite|flat)\b", re.I)


def clean_city(value: str | None) -> str:
    city = " ".join((value or "").split())
    if (not city or len(city) > 60 or len(city.split()) > 5 or not city[0].isalpha()
            or not all(char.isalpha() or char in " .-'’" for char in city)
            or _ADDRESS_COMPONENT.search(city)):
        return ""
    return city if search_terms(city) == city else ""


def invoice_city(text: str) -> str | None:
    labels = r"(?im)^\s*(?:(?:service|billing|delivery|customer) )?city\s*:\s*([^\r\n,]+)"
    for match in re.finditer(labels, text):
        if city := clean_city(match[1]):
            return city
    addresses = (r"(?im)^[ \t]*(?:service address|billing address|delivery address|customer address|bill to|address)"
                 r"[ \t]*:[ \t]*([^\r\n]*(?:\r?\n(?![ \t]*[\w /-]{1,35}:)[ \t]*[^\r\n]+){0,2})")
    for match in re.finditer(addresses, text):
        parts = [part.strip() for part in re.split(r"[,\n]", match[1]) if part.strip()]
        if not parts:
            continue
        has_country = parts[-1].casefold() in {"india", "usa", "us", "united states", "united kingdom", "uk", "europe"}
        if has_country:
            parts.pop()
        if len(parts) >= 2:
            # Prefer the component immediately preceding a state or province with a postal code.
            for left, right in reversed(list(zip(parts, parts[1:]))):
                if _POSTCODE.search(right) and not _ADDRESS_COMPONENT.search(right) and (city := clean_city(left)):
                    return city
            if (has_country or "," in match[1].splitlines()[0]) and (city := clean_city(parts[-1])):
                return city
    return None


def search_terms(value: str | None) -> str:
    text = " ".join((value or "").split())
    clean, warnings = scrub_outbound_text(text)
    if warnings or re.search(r"@|https?://|\b\d{6,}\b|\b(?:account|invoice|customer)[ -]*(?:id|number|#)", clean, re.I):
        return ""
    _, warnings = sanitize_bill_text(clean, is_html=False)
    return clean[:96].strip() if not warnings else ""


@dataclass(frozen=True)
class PlanSearch:
    vendor: str
    category: str
    plan_features: str
    city: str
    country: str
    currency: str
    billing_cycle: str
    current_amount: float

    @property
    def current_monthly(self) -> float | None:
        return _monthly(self.current_amount, self.billing_cycle)

    def queries(self, year: int) -> tuple[str, str]:
        region = " ".join(filter(None, (self.city, self.country)))
        market = f"{region} {self.currency}".strip()
        focus = self.plan_features or (self.vendor if self.category == "subscription" else "")
        return (
            " ".join(filter(None, ("cheapest", self.category, focus, market, f"pricing {year}"))),
            " ".join(filter(None, (self.vendor, "cheaper alternatives", self.category, market, "price per month"))),
        )

    def planner_facts(self) -> dict:
        return asdict(self)


def build_plan_search(bill: BillRecord, *, user_city: str = "", category: str | None = None) -> PlanSearch:
    city = clean_city(bill.city) or clean_city(user_city)
    if not city:
        city = clean_city(os.getenv("USER_CITY", DEFAULT_CITY if bill.currency == "INR" else ""))
    return PlanSearch(search_terms(bill.vendor), search_terms(category) or bill_category(bill),
                      search_terms(bill.plan_features) or search_terms(bill.plan_name),
                      city, _COUNTRIES.get(bill.currency, ""), bill.currency, bill.billing_cycle, bill.amount)


def annual_savings(current_price: float, plan: CompetitorPlan) -> float:
    difference = Decimal(str(current_price)) - Decimal(str(plan.monthly_price))
    return float((difference * 12).quantize(Decimal("0.01")))


def bill_category(bill: BillRecord) -> str:
    text = f"{bill.vendor} {bill.plan_name or ''} {bill.plan_features or ''}"
    for category, pattern in _CATEGORIES:
        if re.search(pattern, text, re.I):
            return category
    return "subscription"


def monthly_equivalent(bill: BillRecord) -> float | None:
    return _monthly(bill.amount, bill.billing_cycle)


def _monthly(amount: float, cycle: str) -> float | None:
    cycle = " ".join(cycle.casefold().split()).removeprefix("per ").removeprefix("every ")
    periods = _PERIODS.get(_PERIOD_ALIASES.get(cycle, cycle))
    return float(Decimal(str(amount)) * periods / 12) if periods else None


def plan_offers(bill: BillRecord, plans: list[CompetitorPlan]) -> list[dict]:
    monthly = monthly_equivalent(bill) or 0
    return [{**plan.model_dump(mode="json", exclude={"currency"}),
             "annual_savings": annual_savings(monthly, plan)} for plan in plans]


_ALERT_TITLES = {
    "DUPLICATE_CHARGE": "Duplicate Charge Detected",
    "MONTHLY_BUDGET_EXCEEDED": "Monthly Budget Exceeded",
    "PRICE_HIKE": "Price Hike Detected",
    "FREE_TRIAL_EXPIRING": "Free Trial Expiring Soon",
    "UNKNOWN_VENDOR_REVIEW": "Unknown Vendor Under Review",
}


def summarize_plans(bill: BillRecord, flags: list[str], plans: list[CompetitorPlan]) -> str:
    summary = [f"📊 {bill.vendor} | {bill.currency} {bill.amount:,.2f} | {bill.billing_cycle}"]
    if flags:
        formatted_alerts = ", ".join(_ALERT_TITLES.get(f, f.replace("_", " ").title()) for f in flags)
        summary.append(f"⚠️ Alerts: {formatted_alerts}")
    if plans:
        summary.append("💡 Cheaper Alternatives Found:")
        monthly = monthly_equivalent(bill) or 0
        for plan in plans:
            savings = annual_savings(monthly, plan)
            name = f"{plan.provider} · {plan.plan_name}" if plan.plan_name and plan.plan_name != plan.provider else plan.provider
            summary.append(
                f"  • {name}: {plan.currency} {plan.monthly_price:,.2f}/month | "
                f"Est. Savings: {plan.currency} {savings:,.2f}/year ({plan.source})\n"
                f"    🔗 {plan.url}"
            )
    else:
        summary.append("💡 No cheaper comparable plan recorded.")
    return "\n".join(summary)
