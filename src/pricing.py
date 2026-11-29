"""Search for comparable monthly plans and calculate annual savings."""

import json
import logging
import os
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import urlsplit

import httpx
from src.config import load_dotenv
from pydantic import ValidationError

from src.money import AMOUNT, parse_amount
from src.policy import PolicyEngine
from src.plan_comparison import annual_savings as annual_savings, bill_category as bill_category
from src.plan_comparison import monthly_equivalent as monthly_equivalent, plan_offers as plan_offers
from src.plan_comparison import summarize_plans as summarize_plans
from src.schemas import CompetitorPlan

_LOG = logging.getLogger(__name__)
_FALLBACK = Path(__file__).resolve().parents[1] / "data" / "fallback_plans.json"
_DEADLINE = ContextVar("price_search_deadline", default=float("inf"))
_CATEGORIES = {"broadband", "mobile", "streaming", "cloud storage", "energy", "utilities"}
_MARKETS = {"INR": "India", "USD": "United States", "EUR": "Spain", "GBP": "United Kingdom"}
_CURRENCY = {"INR": r"(?:\bINR\b|\bRs\.?|₹)", "USD": r"(?:\bUSD\b|US\$|\$)",
             "GBP": r"(?:\bGBP\b|£)", "EUR": r"(?:\bEUR\b|€)"}
_MONTH = r"(?:\s*(?:/|per\s+|a\s+|for\s+(?:1\s+)?|each\s+)\s*(?:month|mo|m)\b|\s+monthly\b)"
_PREFIX_MONTH = r"\bmonthly\s+(?:(?:plan|rental|price|fee|cost)\s*)?[:–-]?\s*"


def _keenable(query: str, key: str | None) -> list[dict]:
    endpoint = "https://api.keenable.ai/v1/search"
    if key:
        headers = {"X-API-Key": key}
    else:
        endpoint += "/public"
        headers = {"X-Keenable-Title": "BillGuard"}
    for attempt in range(3):
        remaining = _DEADLINE.get() - monotonic()
        if remaining <= 0:
            break
        PolicyEngine().check_action("find_cheaper_plans")
        try:
            response = httpx.post(
                endpoint, headers=headers,
                json={"query": query, "max_results": 12, "snippet_max_length": 1200,
                      "mode": "realtime"}, timeout=min(remaining, 3),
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
            delay = max(2 ** attempt, int(retry_after) if retry_after.isdecimal() else 0)
            if delay >= _DEADLINE.get() - monotonic():
                break
            sleep(delay)
    _LOG.warning("Keenable search failed")
    return []


def _ddgs(query: str) -> list[dict]:
    PolicyEngine().check_action("find_cheaper_plans")
    remaining = _DEADLINE.get() - monotonic()
    if remaining <= 0:
        return []
    try:
        from ddgs import DDGS
        from ddgs.exceptions import DDGSException
    except ImportError as error:
        _LOG.warning("DDGS search unavailable (%s)", type(error).__name__)
        return []
    try:
        return DDGS(timeout=min(remaining, 2)).text(query, max_results=12, backend="duckduckgo")
    except (DDGSException, OSError) as error:
        _LOG.warning("DDGS search unavailable (%s)", type(error).__name__)
        return []


def _live_plans(rows: list[dict], currency: str, source: str) -> list[CompetitorPlan]:
    money = _CURRENCY.get(currency, rf"\b{re.escape(currency)}\b")
    amount = rf"(?P<price>{AMOUNT})(?![\d.,])"
    after = re.compile(rf"{money}\s*{amount}(?:\s*\+\s*(?:GST|tax))?{_MONTH}", re.I)
    suffix = re.compile(rf"{amount}\s*{money}(?:{_MONTH}|/mes\b|\s+al\s+mes\b)", re.I)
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
                [*after.finditer(text), *before.finditer(text), *suffix.finditer(text)], key=lambda match: match.start()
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
                    monthly_price=parse_amount(match["price"]),
                    currency=currency, url=url, source=source,
                ))
                break
        except (ValidationError, ValueError):
            continue
    return plans


def _extract_tier(text: str) -> tuple[int, str] | None:
    match = re.search(r"\b(\d{1,4})\s*(mbps|gbps|gb|tb)\b", text or "", re.I)
    if not match:
        return None
    val = int(match.group(1))
    unit = match.group(2).lower()
    if unit == "gbps":
        return val * 1000, "mbps"
    if unit == "tb":
        return val * 1024, "gb"
    return val, unit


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
    token = _DEADLINE.set(monotonic() + 4)
    try:
        return _search_plans(vendor, category, current_price, currency)
    finally:
        _DEADLINE.reset(token)


def _search_plans(vendor: str, category: str, current_price: float, currency: str) -> list[CompetitorPlan]:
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
    if live and (_cheaper(live, vendor, current_price) or currency == "INR"):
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
    if live and currency == "INR":
        return _cheaper(live, vendor, current_price)
    if options := _cheaper(live, vendor, current_price):
        return options
    _LOG.warning("No monthly price found in live results; source=sandbox_fallback")
    return reference_plans(vendor, category, current_price, currency)


def reference_plans(vendor: str, category: str, current_price: float, currency: str) -> list[CompetitorPlan]:
    """Read the bundled monthly price references without contacting a search provider."""
    PolicyEngine().check_action("find_cheaper_plans")
    rows = json.loads(_FALLBACK.read_text(encoding="utf-8"))["categories"].get(category, [])
    fallback = [
        CompetitorPlan.model_validate({**row, "source": "sandbox_fallback"})
        for row in rows if row["currency"] == currency
    ]
    return _cheaper(fallback, vendor, current_price)
