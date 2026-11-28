"""Search for comparable monthly plans and calculate annual savings."""

import json
import logging
import os
import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from time import sleep
from urllib.parse import urlsplit

import httpx
from ddgs import DDGS
from ddgs.exceptions import DDGSException
from dotenv import load_dotenv
from pydantic import ValidationError

from src.policy import PolicyEngine
from src.schemas import BillRecord, CompetitorPlan

_LOG = logging.getLogger(__name__)
_FALLBACK = Path(__file__).resolve().parents[1] / "data" / "fallback_plans.json"
_CATEGORIES = {"broadband", "mobile", "streaming"}
_MARKETS = {"INR": "India", "USD": "United States", "GBP": "United Kingdom"}
_CURRENCY = {"INR": r"(?:\bINR\b|\bRs\.?|₹)", "USD": r"(?:\bUSD\b|US\$|\$)",
             "GBP": r"(?:\bGBP\b|£)", "EUR": r"(?:\bEUR\b|€)"}
_MONTH = r"(?:\s*(?:/|per\s+|a\s+|for\s+(?:1\s+)?|each\s+)\s*(?:month|mo|m)\b|\s+monthly\b)"
_PREFIX_MONTH = r"\bmonthly\s+(?:(?:plan|rental|price|fee|cost)\s*)?[:–-]?\s*"


def annual_savings(current_price: float, plan: CompetitorPlan) -> float:
    difference = Decimal(str(current_price)) - Decimal(str(plan.monthly_price))
    return float((difference * 12).quantize(Decimal("0.01")))


def _keenable(query: str, key: str | None) -> list[dict]:
    endpoint = "https://api.keenable.ai/v1/search"
    if key:
        headers = {"X-API-Key": key}
    else:
        endpoint += "/public"
        headers = {"X-Keenable-Title": "BillGuard"}
    for attempt in range(3):
        PolicyEngine().check_action("find_cheaper_plans")
        try:
            response = httpx.post(
                endpoint, headers=headers,
                json={"query": query, "max_results": 12, "snippet_max_length": 1200,
                      "mode": "realtime"}, timeout=8,
            )
            response.raise_for_status()
            rows = response.json().get("results")
            return rows if isinstance(rows, list) else []
        except httpx.HTTPStatusError as error:
            if error.response.status_code not in {429, 503}:
                break
            retry_after = error.response.headers.get("Retry-After", "")
            if retry_after.isdecimal() and int(retry_after) > 8:
                break
        except httpx.TimeoutException:
            retry_after = ""
        except (httpx.RequestError, ValueError, AttributeError):
            break
        if attempt < 2:
            sleep(max(2 ** attempt, int(retry_after) if retry_after.isdecimal() else 0))
    _LOG.warning("Keenable search failed")
    return []


def _ddgs(query: str) -> list[dict]:
    PolicyEngine().check_action("find_cheaper_plans")
    try:
        return DDGS(timeout=8).text(query, max_results=12, backend="duckduckgo")
    except (DDGSException, ImportError, OSError) as error:
        _LOG.warning("DDGS search unavailable (%s)", type(error).__name__)
        return []


def _live_plans(rows: list[dict], currency: str, source: str) -> list[CompetitorPlan]:
    money = _CURRENCY.get(currency, rf"\b{re.escape(currency)}\b")
    amount = r"(?P<price>\d[\d,]*(?:\.\d{1,2})?)(?![\d.,])"
    after = re.compile(rf"{money}\s*{amount}(?:\s*\+\s*(?:GST|tax))?{_MONTH}", re.I)
    before = re.compile(rf"{_PREFIX_MONTH}{money}\s*{amount}", re.I)
    plans = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = row.get("url") or row.get("href") or ""
        if not isinstance(url, str):
            continue
        try:
            address = urlsplit(url)
            if address.scheme != "https" or not address.hostname or address.username:
                continue
            title = str(row.get("title") or address.hostname)
            snippet = row.get("snippet") or row.get("body") or ""
            text = f"{title} | {snippet}"
            matches = sorted(
                [*after.finditer(text), *before.finditer(text)], key=lambda match: match.start()
            )
            for match in matches:
                before_price = text[max(0, match.start() - 30):match.start()]
                after_price = text[match.end():match.end() + 35]
                if re.search(r"\b(?:worth|installation fee|deposit)\s*$", before_price, re.I):
                    continue
                if re.match(r"\s*(?:/|for\s+)(?:\d+\s*)?(?:year|days)", after_price, re.I):
                    continue
                plans.append(CompetitorPlan(
                    provider=address.hostname.removeprefix("www."), plan_name=title,
                    monthly_price=float(match["price"].replace(",", "")),
                    currency=currency, url=url, source=source,
                ))
                break
        except (ValidationError, ValueError):
            continue
    return plans


def _cheaper(plans: list[CompetitorPlan], vendor: str, price: float) -> list[CompetitorPlan]:
    results = {}
    normalized_vendor = re.sub(r"[^a-z0-9]", "", vendor.casefold())
    for plan in sorted(plans, key=lambda option: option.monthly_price):
        provider = re.sub(r"[^a-z0-9]", "", plan.provider.casefold())
        title = re.sub(r"[^a-z0-9]", "", plan.plan_name.casefold())
        if normalized_vendor and (normalized_vendor in provider or normalized_vendor in title):
            continue
        if 0 < plan.monthly_price < price:
            results.setdefault((plan.provider, plan.monthly_price), plan)
    return list(results.values())[:5]


def find_cheaper_plans(
    vendor: str, category: str, current_price: float, currency: str
) -> list[CompetitorPlan]:
    """Return cheaper live plans, or labeled sandbox data when live pricing fails."""
    PolicyEngine().check_action("find_cheaper_plans")
    load_dotenv()
    category = category.casefold()
    currency = currency.upper()
    if category not in _CATEGORIES or not re.fullmatch(r"[A-Z]{3}", currency):
        return []
    market = _MARKETS.get(currency, "")
    query = f"{category} monthly plan price {currency} {market} {datetime.now(UTC).year}"
    key = os.getenv("KEENABLE_API_KEY")
    live = _live_plans(_keenable(query, key), currency, "keenable") if key else []
    if live:
        return _cheaper(live, vendor, current_price)
    for search in (query, f"{market} {category} plans price per month official provider"):
        live.extend(_live_plans(_ddgs(search), currency, "ddgs"))
        if _cheaper(live, vendor, current_price):
            return _cheaper(live, vendor, current_price)
    if not key and not live:
        if category == "broadband" and currency == "INR":
            for domain in ("jio.com", "airtel.in"):
                official = f"India fibre broadband plans price per month site:{domain}"
                rows = _keenable(official, None)
                live.extend(_live_plans(rows, currency, "keenable_public"))
        if not live:
            live = _live_plans(_keenable(query, None), currency, "keenable_public")
    if live:
        return _cheaper(live, vendor, current_price)
    _LOG.warning("No monthly price found in live results; source=sandbox_fallback")
    rows = json.loads(_FALLBACK.read_text(encoding="utf-8"))["categories"].get(category, [])
    fallback = [
        CompetitorPlan.model_validate({**row, "source": "sandbox_fallback"})
        for row in rows if row["currency"] == currency
    ]
    return _cheaper(fallback, vendor, current_price)


def bill_category(bill: BillRecord) -> str | None:
    text = f"{bill.vendor} {bill.plan_name or ''}".casefold()
    for category, words in (
        ("broadband", ("broadband", "fiber", "fibre")),
        ("mobile", ("mobile", "prepaid", "postpaid", "cellular")),
        ("streaming", ("streaming", "ott", "netflix", "spotify", "entertainment", "streamplus")),
    ):
        if any(word in text for word in words):
            return category
    return None


def summarize_plans(bill: BillRecord, flags: list[str], plans: list[CompetitorPlan]) -> str:
    summary = [f"{bill.vendor} | {bill.currency} {bill.amount:,.2f} | {bill.billing_cycle}"]
    if flags:
        summary.append(f"Alerts: {', '.join(flags)}")
    for plan in plans:
        summary.append(
            f"{plan.provider} | {plan.currency} {plan.monthly_price:,.2f}/month | "
            f"estimated annual savings {annual_savings(bill.amount, plan):,.2f} "
            f"({plan.source})\n{plan.url}"
        )
    return "\n".join(summary)
