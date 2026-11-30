"""Read recurring price evidence from provider search results."""

import re
from html import unescape
from urllib.parse import urlsplit

from pydantic import ValidationError

from src.money import AMOUNT, parse_amount
from src.schemas import CompetitorPlan

_CURRENCY = {"INR": r"(?:\bINR\b|\bRs\.?|₹)", "USD": r"(?:\bUSD\b|\bUS\$|(?<![\w$])\$)",
             "GBP": r"(?:\bGBP\b|£)", "EUR": r"(?:\bEUR\b|€)"}
_UNIT = (r"months?|mo|m|mes|years?|yr|an|annum|quarters?|weeks?|wk")
_PERIOD = (rf"(?:\s*(?:/|per\s+|a\s+|each\s+|for\s+1\s+|al\s+)\s*(?P<period>{_UNIT})\b"
           r"|\s+(?P<adverb>monthly|annually|yearly|quarterly|weekly)\b)")
_PREFIX = r"\b(?P<cycle>monthly|annual|yearly|quarterly|weekly)\s+(?:(?:plan|rental|price|fee|cost|premium)\s*)?[:–-]?\s*"
_INELIGIBLE = re.compile(r"\b(?:worth|installation(?: fee)?|deposit|activation(?: fee)?|setup(?: fee)?|"
                         r"registration(?: fee)?|(?:fixed|meter|service|delivery) charges?|(?:estimated|example) bill|"
                         r"save|savings(?: of)?|credit|(?:starts?|starting) (?:at|from)|as low as|from)\s*[:–-]?\s*$", re.I)
_EDITORIAL = re.compile(r"\b(?:everything you need|all you need|what you should know|check (?:details|price)|"
                        r"best plans|full details|explained|review|latest news|here['’]s|how to (?:get|buy))\b", re.I)
_ONGOING_FREE = re.compile(r"\b(?:free forever|always free|permanent free|no trial period)\b", re.I)


def _plan_name(title: str, provider: str) -> str:
    title = unescape(title)
    title = re.split(r"\s+[|–—-]\s+|:\s", title, maxsplit=1)[0]
    title = _EDITORIAL.split(title, maxsplit=1)[0]
    title = re.sub(r"^(?:(?:Top|Best|Cheapest)\s+)(?:\d+\s+)?", "", title, flags=re.I)
    title = re.sub(r"\s+(?:per\s+month|/mo(?:nth)?|monthly price)\b", "", title, flags=re.I)
    return " ".join(title.split()).strip(" ,:–-")[:96] or f"{provider} plan"


def _monthly(price: float, period: str) -> float:
    if period.startswith(("y", "an")):
        return price / 12
    if period.startswith("q"):
        return price / 3
    if period.startswith("w"):
        return price * 52 / 12
    return price


def live_plans(rows: list[dict], currency: str, source: str) -> list[CompetitorPlan]:
    money = _CURRENCY.get(currency, rf"\b{re.escape(currency)}\b")
    amount = rf"(?P<price>{AMOUNT})(?![\d.,])"
    after = re.compile(rf"{money}\s*{amount}(?:\s*\+\s*(?:GST|tax))?{_PERIOD}", re.I)
    suffix = re.compile(rf"(?<![\d.,]){amount}\s*{money}{_PERIOD}", re.I)
    before = re.compile(rf"{_PREFIX}{money}\s*{amount}", re.I)
    plans = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = row.get("url") or row.get("href")
        if not isinstance(url, str):
            continue
        try:
            address = urlsplit(url)
            if address.scheme != "https" or not address.hostname or address.username or address.password:
                continue
            provider = address.hostname.removeprefix("www.")
            title = str(row.get("title") or provider)
            snippet = row.get("snippet") or row.get("body") or ""
            text = unescape(f"{title} | {snippet}")
            matches = sorted((match for regex in (after, suffix, before) for match in regex.finditer(text)),
                             key=lambda match: (match.start("price"), -match.end()))
            for match in matches:
                prefix = text[max(0, match.start() - 40):match.start()]
                tail = text[match.end():match.end() + 50]
                if currency == "USD" and "$" in match[0] and re.search(
                    r"\b(?:CAD|AUD|NZD|SGD|HKD|MXN|BRL|CA|AU|NZ|SG|HK|MX)\s*$", prefix, re.I,
                ):
                    continue
                if _INELIGIBLE.search(prefix) or re.match(
                    r"\s*(?:/|for\s+)(?:\d+\s*)?(?:days?|years?)|\s*(?:for|during)\s+(?:the\s+)?first\b", tail, re.I,
                ):
                    continue
                group = match.groupdict()
                period = group.get("period") or group.get("adverb") or group.get("cycle")
                price = _monthly(parse_amount(match["price"]), period.casefold())
                if price == 0 and not _ONGOING_FREE.search(text):
                    continue
                plans.append(CompetitorPlan(provider=provider, plan_name=_plan_name(title, provider),
                                            monthly_price=price, currency=currency, url=url, source=source))
                break
        except (ValidationError, ValueError):
            continue
    return plans
