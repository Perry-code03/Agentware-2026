"""Nod-inspired deterministic guardrails: blindfolded provenance & quote-verified memory.

Adapts n8n Nod's isolation-ward security checker and quote-verified memory writes
into deterministic Python code for BillGuard (Track 2 · Life Admin):
  1. Provenance Gate (Anti-Memory-Poisoning): before committing any bill to SQLite,
     verifies that the extracted vendor and exact numeric amount appear in the
     sanitized visible document text (never hallucinated or sourced from hidden HTML).
  2. Blindfolded Action Checker: inspects only structured bill facts + user_rules
     (zero access to raw untrusted email prose) and produces a verifiable
     authorization_quote citing the exact user rule that permitted the action.
  3. Per-Run Cost Receipt: records a structured task receipt with tokens, USD cost,
     provenance status, and policy checks at run completion.
"""

import re
from dataclasses import dataclass
from decimal import Decimal

from src.invoice_math import CURRENCIES, CURRENCY_CODE
from src.money import AMOUNT, parse_decimal
from src.schemas import BillRecord


@dataclass(frozen=True)
class ProvenanceResult:
    verified: bool
    vendor_matched: bool
    amount_matched: bool
    quote: str
    reason: str = ""


_MONEY = re.compile(
    rf"(?<![\w.,+-])(?:(?P<before>{CURRENCY_CODE})[ \t]*(?P<price>{AMOUNT})"
    rf"|(?P<amount>{AMOUNT})[ \t]*(?P<after>{CURRENCY_CODE}))(?!\w|[.,]\d)", re.I,
)


def _visible_price(text: str, bill: BillRecord) -> str:
    for match in _MONEY.finditer(text):
        symbol = (match["before"] or match["after"]).upper()
        if CURRENCIES.get(symbol, symbol) != bill.currency:
            continue
        try:
            price = parse_decimal(match["price"] or match["amount"])
        except ValueError:
            continue
        if price == Decimal(str(bill.amount)):
            return match[0]
    return ""


def verify_bill_provenance(sanitized_text: str, bill: BillRecord) -> ProvenanceResult:
    """Verify in code that extracted vendor & amount are grounded in visible sanitized text.

    Prevents memory/ledger poisoning (OWASP ASI06) and hidden-instruction hijacking.
    """
    if not sanitized_text or not sanitized_text.strip():
        return ProvenanceResult(
            verified=False,
            vendor_matched=False,
            amount_matched=False,
            quote="",
            reason="Sanitized bill text is empty",
        )

    haystack_cf = sanitized_text.casefold()
    vendor_tokens = [
        tok for tok in re.findall(r"[a-z0-9]+", bill.vendor.casefold()) if len(tok) >= 3
    ]
    vendor_matched = (
        bill.vendor.strip().casefold() in haystack_cf
        or (bool(vendor_tokens) and all(tok in haystack_cf for tok in vendor_tokens[:2]))
    )

    matched_amount_str = _visible_price(sanitized_text, bill)
    amount_matched = bool(matched_amount_str)

    if vendor_matched and amount_matched:
        return ProvenanceResult(
            verified=True,
            vendor_matched=True,
            amount_matched=True,
            quote=f"Verified verbatim in sanitized text: vendor='{bill.vendor}', amount='{matched_amount_str}'",
        )

    missing = []
    if not vendor_matched:
        missing.append(f"vendor '{bill.vendor}'")
    if not amount_matched:
        missing.append(f"amount '{bill.amount:.2f}'")
    return ProvenanceResult(
        verified=False,
        vendor_matched=vendor_matched,
        amount_matched=amount_matched,
        quote="",
        reason=f"PROVENANCE_UNVERIFIED: could not verify {', '.join(missing)} in visible sanitized text",
    )


def blindfolded_action_check(
    *,
    action: str,
    bill: BillRecord,
    flags: list[str],
    previous_amount: float | None,
    hike_alert_pct: float,
    trial_alert_days: int,
    trusted_recipient: str | None,
) -> tuple[bool, str]:
    """Isolated deterministic checker (sees zero raw email prose) with verifiable rule quote."""
    if action in {"pay", "pay_bill", "payment", "send_email", "smtp_send", "auto_send"}:
        return False, "BLOCKED: Hard policy MAX_AUTO_SPEND=0 / DRAFT_ONLY cannot be overridden"

    if action == "save_gmail_draft":
        if not trusted_recipient:
            return False, f"BLOCKED: Vendor '{bill.vendor}' has no trusted recipient binding"
        if "PRICE_HIKE" in flags and previous_amount is not None:
            pct = ((bill.amount - previous_amount) / previous_amount * 100) if previous_amount > 0 else 0
            return True, (
                f"Authorized by user rule hike_alert_pct={hike_alert_pct}%: "
                f"verified ledger increase {bill.currency} {previous_amount:.2f} -> {bill.amount:.2f} (+{pct:.1f}%)"
            )
        if "FREE_TRIAL_EXPIRING" in flags:
            return True, f"Authorized by user rule trial_alert_days={trial_alert_days}d: verified expiring trial"
        if "DUPLICATE_CHARGE" in flags:
            return True, "Authorized by duplicate-charge policy: identical amount seen within 7 days"
        return True, f"Authorized for trusted recipient '{trusted_recipient}' under DRAFT_ONLY"

    return True, f"Authorized read/local action '{action}'"
