"""Deterministic authorization checks for BillGate operations."""

import os
from collections.abc import Callable, Iterable
from decimal import Decimal, InvalidOperation
from typing import Final

from src.schemas import PolicyDecision

MAX_AUTO_SPEND: Final = 0
OUTBOUND_EMAIL_MODE: Final = "DRAFT_ONLY"
MAX_RUN_COST_USD: Final = 0.25
MAX_EMAILS_PER_RUN: Final = 10
GMAIL_DRAFTS: Final = "[Gmail]/Drafts"

_PAYMENT_ACTIONS = frozenset({
    "payment", "pay", "pay_bill", "bank_transfer", "wire_transfer",
    "card_charge", "charge_card", "subscription_confirmation",
    "confirm_subscription", "purchase", "switch_subscription",
})
_SEND_ACTIONS = frozenset({"send_email", "smtp_send", "auto_send"})
_VENDOR_ACTIONS = frozenset({"save_gmail_draft", "prepare_switch"})
_ALLOWED_ACTIONS = frozenset({
    "fetch_unread_bills_imap", "load_local_file", "extract_bill_json",
    "find_cheaper_plans", "create_ics_reminder", "send_webhook_alert",
    "telegram_poll", "telegram_download", "telegram_reply",
    "check_bill_history", "queue_human_approval", "save_budget_rules",
    "resolve_human_approval", "export_approval_draft", "archive_processed_bill",
    "append_test_bill", "inject_test_email", "reset_records", "allow_vendor",
})


class PolicyViolation(RuntimeError):
    def __init__(self, rule_triggered: str) -> None:
        super().__init__(rule_triggered)
        self.decision = PolicyDecision(verdict="BLOCK", rule_triggered=rule_triggered)


class PolicyEngine:
    def __init__(self, allowed_vendors: Iterable[str] = (), *,
                 vendor_lookup: Callable[[str], bool] | None = None) -> None:
        self.vendor_lookup = vendor_lookup
        self.allowed_vendors = frozenset(
            vendor.strip().casefold() for vendor in allowed_vendors if vendor.strip()
        )

    def is_vendor_allowed(self, vendor: str) -> bool:
        return (self.vendor_lookup(vendor) if self.vendor_lookup
                else vendor.strip().casefold() in self.allowed_vendors)

    def check_action(
        self,
        action: str,
        *,
        vendor: str | None = None,
        mailbox: str | None = None,
        cost_usd: float | Decimal = 0,
        estimated_call_cost_usd: float | Decimal | None = None,
        emails_processed: int | None = None,
    ) -> PolicyDecision:
        """Authorize an operation using its fixed tool name."""
        if action == "upload_cloud_vision":
            if os.getenv("ALLOW_CLOUD_VISION", "").strip().lower() != "true":
                raise PolicyViolation("cloud_vision_blocked_by_policy")
            return PolicyDecision(verdict="ALLOW")
        if action in _PAYMENT_ACTIONS:
            raise PolicyViolation("MAX_AUTO_SPEND_ZERO")
        if action in _SEND_ACTIONS:
            raise PolicyViolation(OUTBOUND_EMAIL_MODE)
        if action not in _ALLOWED_ACTIONS and action not in _VENDOR_ACTIONS:
            raise PolicyViolation("UNKNOWN_ACTION")
        if action in _VENDOR_ACTIONS:
            if not vendor or not self.is_vendor_allowed(vendor):
                raise PolicyViolation("UNKNOWN_VENDOR_REVIEW")
        if action == "save_gmail_draft":
            if mailbox != GMAIL_DRAFTS:
                raise PolicyViolation(OUTBOUND_EMAIL_MODE)
            return PolicyDecision(verdict="DRAFT_ONLY", rule_triggered=OUTBOUND_EMAIL_MODE)
        if action == "extract_bill_json":
            if estimated_call_cost_usd is None or emails_processed is None:
                raise PolicyViolation("MISSING_LLM_BUDGET")
            self.check_cost(cost_usd, estimated_call_cost_usd, emails_processed)
        return PolicyDecision(verdict="ALLOW")

    def check_cost(
        self,
        cost_usd: float | Decimal,
        estimated_call_cost_usd: float | Decimal = 0,
        emails_processed: int = 0,
    ) -> PolicyDecision:
        """Check projected spend and the count before processing the next email."""
        if type(emails_processed) is not int or not 0 <= emails_processed < MAX_EMAILS_PER_RUN:
            raise PolicyViolation("MAX_EMAILS_PER_RUN")
        try:
            spent = Decimal(str(cost_usd))
            estimate = Decimal(str(estimated_call_cost_usd))
        except InvalidOperation:
            raise PolicyViolation("MAX_RUN_COST_USD") from None
        cap = Decimal(str(MAX_RUN_COST_USD))
        if (
            not spent.is_finite() or not estimate.is_finite()
            or not 0 <= spent < cap or not 0 <= estimate <= cap
            or spent + estimate > cap
        ):
            raise PolicyViolation("MAX_RUN_COST_USD")
        return PolicyDecision(verdict="ALLOW")
