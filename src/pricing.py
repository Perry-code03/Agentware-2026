"""Search for comparable monthly plans and calculate annual savings."""

import json
import logging
import os
import re
from collections.abc import Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep

import httpx
from dotenv import load_dotenv

from src.audit import import_error_detail
from src.policy import PolicyEngine
from src.plan_comparison import PlanSearch, build_plan_search
from src.plan_price_parser import live_plans as _live_plans
from src.plan_comparison import annual_savings as annual_savings, bill_category as bill_category
from src.plan_comparison import monthly_equivalent as monthly_equivalent, plan_offers as plan_offers
from src.plan_comparison import summarize_plans as summarize_plans
from src.schemas import BillRecord, CompetitorPlan

_LOG = logging.getLogger(__name__)
_FALLBACK = Path(__file__).resolve().parents[1] / "data" / "fallback_plans.json"
_DEADLINE = ContextVar("price_search_deadline", default=float("inf"))
_CHECK_KILL: ContextVar[Callable[[], None]] = ContextVar("price_search_check_kill", default=lambda: None)


def compare_plans(lookup, search: PlanSearch, check_kill: Callable[[], None]) -> list[CompetitorPlan]:
    token = _CHECK_KILL.set(check_kill)
    try:
        check_kill()
        plans = lookup(search)
        check_kill()
        return plans
    finally:
        _CHECK_KILL.reset(token)


def _keenable(query: str, key: str | None) -> list[dict]:
    endpoint = "https://api.keenable.ai/v1/search"
    if key:
        headers = {"X-API-Key": key}
    else:
        endpoint += "/public"
        headers = {"X-Keenable-Title": "BillGate"}
    for attempt in range(3):
        _CHECK_KILL.get()()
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
            _CHECK_KILL.get()()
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
    _CHECK_KILL.get()()
    PolicyEngine().check_action("find_cheaper_plans")
    remaining = _DEADLINE.get() - monotonic()
    if remaining <= 0:
        return []
    try:
        from ddgs import DDGS
        from ddgs.exceptions import DDGSException

        try:
            rows = DDGS(timeout=min(remaining, 2)).text(query, max_results=12, backend="duckduckgo")
            _CHECK_KILL.get()()
            return rows
        except (DDGSException, OSError) as error:
            _LOG.warning("DDGS search unavailable (%s)", type(error).__name__)
    except ImportError as error:
        # DDGS also imports its native dependencies lazily when instantiated.
        _LOG.warning("DDGS search unavailable (%s)", import_error_detail(error))
    return []


def _cheaper(plans: list[CompetitorPlan], vendor: str, price: float) -> list[CompetitorPlan]:
    results = {}
    normalized_vendor = re.sub(r"[^a-z0-9]", "", vendor.casefold())
    for plan in sorted(plans, key=lambda option: option.monthly_price):
        provider = re.sub(r"[^a-z0-9]", "", plan.provider.casefold())
        title = re.sub(r"[^a-z0-9]", "", plan.plan_name.casefold())
        if normalized_vendor and (normalized_vendor in provider or normalized_vendor in title):
            continue
        if 0 <= plan.monthly_price < price:
            results.setdefault((plan.provider, plan.monthly_price), plan)
    return list(results.values())[:3]


def _search_parameters(
    search: PlanSearch | str, category: str | None, current_price: float, currency: str,
) -> PlanSearch:
    if isinstance(search, PlanSearch):
        return search
    bill = BillRecord(vendor=search, amount=current_price, currency=currency.upper())
    return build_plan_search(bill, category=category)


def find_cheaper_plans(
    vendor: PlanSearch | str, category: str | None = None, current_price: float = 0, currency: str = "INR",
) -> list[CompetitorPlan]:
    PolicyEngine().check_action("find_cheaper_plans")
    load_dotenv()
    search = _search_parameters(vendor, category, current_price, currency)
    monthly = search.current_monthly
    if not monthly or monthly <= 0:
        return []
    token = _DEADLINE.set(monotonic() + 4)
    try:
        queries = search.queries(datetime.now(UTC).year)
        key = os.getenv("KEENABLE_API_KEY", "").strip()
        if key:
            live = [plan for query in queries
                    for plan in _live_plans(_keenable(query, key), search.currency, "keenable")]
            if result := _cheaper(live, search.vendor, monthly):
                return result
        live = [plan for query in queries for plan in _live_plans(_ddgs(query), search.currency, "ddgs")]
        if result := _cheaper(live, search.vendor, monthly):
            return result
        if not key:
            live = [plan for query in queries
                    for plan in _live_plans(_keenable(query, None), search.currency, "keenable_public")]
        return _cheaper(live, search.vendor, monthly)
    finally:
        _DEADLINE.reset(token)


def fallback_plans(
    vendor: PlanSearch | str, category: str | None = None, current_price: float = 0, currency: str = "INR",
) -> list[CompetitorPlan]:
    PolicyEngine().check_action("find_cheaper_plans")
    search = _search_parameters(vendor, category, current_price, currency)
    fallback_category = {
        "fiber broadband": "broadband", "mobile postpaid": "mobile", "mobile prepaid": "mobile",
    }.get(search.category, search.category.casefold())
    rows = json.loads(_FALLBACK.read_text(encoding="utf-8"))["categories"].get(fallback_category, [])
    fallback = [
        CompetitorPlan.model_validate({**row, "source": "sandbox_fallback"})
        for row in rows if row["currency"] == search.currency
    ]
    return _cheaper(fallback, search.vendor, search.current_monthly or 0)
