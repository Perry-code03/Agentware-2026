"""Dispatch Gemini tool calls using trusted bill facts and deterministic policy."""

import imaplib
import json
from collections.abc import Callable
from dataclasses import dataclass, field

from src.audit import import_error_detail
from src.firewall import sanitize_bill_text
from src.ledger import Ledger
from src.plan_comparison import PlanSearch, annual_savings, build_plan_search
from src.policy import GMAIL_DRAFTS, PolicyEngine, PolicyViolation
from src.pricing import compare_plans, find_cheaper_plans
from src.schemas import BillRecord, CompetitorPlan

_SPECS = {
    "check_bill_history": ("Read previous amount and verified anomaly flags.",
                           {"vendor": "STRING", "amount": "NUMBER", "currency": "STRING"}),
    "search_cheaper_plans": ("Search for cheaper alternatives using the verified plan and market details.",
                            {"vendor": "STRING", "category": "STRING",
                             "current_price": "NUMBER", "currency": "STRING"}),
    "draft_dispute_email": ("Hold a Gmail draft for review for a verified anomaly and trusted recipient.",
                           {"vendor": "STRING", "to_email": "STRING", "old_price": "NUMBER",
                            "new_price": "NUMBER", "competitor_url": "STRING"}),
    "create_calendar_reminder": ("Request a reminder for the verified deadline, subject to the pricing result.",
                                 {"vendor": "STRING", "due_date": "STRING", "amount": "NUMBER"}),
    "queue_human_approval": ("Record a proposal for human review without executing it. "
                             "Allowed action_type: review_bill, draft_dispute, calendar_reminder.",
                             {"vendor": "STRING", "action_type": "STRING", "summary": "STRING",
                              "draft_body": "STRING"}),
}

DECLARATIONS = [
    {"name": name, "description": purpose, "parameters": {
        "type": "OBJECT", "properties": {key: {"type": kind} for key, kind in shape.items()},
        "required": list(shape),
    }}
    for name, (purpose, shape) in _SPECS.items()
]

_ACTIONS = {
    "check_bill_history": "check_bill_history", "search_cheaper_plans": "find_cheaper_plans",
    "draft_dispute_email": "save_gmail_draft", "create_calendar_reminder": "create_ics_reminder",
    "queue_human_approval": "queue_human_approval",
}
_REVIEW_TYPES = {"review_bill", "draft_dispute", "calendar_reminder"}


@dataclass
class BillTools:
    bill: BillRecord
    ledger: Ledger
    message_id: str
    flags: list[str]
    policy: PolicyEngine
    contacts: dict[str, str]
    check_kill: Callable
    event: Callable
    local_actions_only: bool = False
    run_id: str = "tool-review"
    price_search: Callable | None = None
    plan_search: PlanSearch | None = None
    plans: list[CompetitorPlan] = field(default_factory=list, init=False)
    comparison_plans: list[CompetitorPlan] = field(default_factory=list, init=False)
    completed: dict = field(default_factory=dict, init=False)

    @property
    def deadline(self) -> str:
        due = (self.bill.trial_end_date if self.bill.is_free_trial else None) or self.bill.renewal_date
        return due.isoformat() if due else ""

    @property
    def recipient(self) -> str:
        return "" if self.local_actions_only else self.contacts.get(self.bill.vendor.strip().casefold(), "")

    @property
    def pricing_request(self) -> PlanSearch:
        return self.plan_search or build_plan_search(self.bill, user_city=self.ledger.preferences.rules().user_city)

    def call(self, name: str, args: dict) -> dict:
        self.check_kill()
        purpose, shape = _SPECS.get(name, ("Review an unregistered tool request.", {}))
        tool = name[:80]
        recorded = {key: value[:180] if isinstance(value, str) else value
                    for key, value in args.items() if key in shape and
                    (isinstance(value, str) or (type(value) in (int, float) and -1e12 <= value <= 1e12))}
        self.event("TOOL_CALL", f"{tool} {json.dumps(recorded, ensure_ascii=False)}",
                   tool=tool, arguments=recorded, step=purpose)
        try:
            if name not in _ACTIONS:
                raise PolicyViolation("UNKNOWN_TOOL")
            action = _ACTIONS[name]
            context = {"vendor": self.bill.vendor, "mailbox": GMAIL_DRAFTS} if action == "save_gmail_draft" else {}
            policy = self.policy.check_action(action, **context)
            self._validate(args, shape)
            if name in self.completed:
                if args != self.completed[name][0]:
                    raise PolicyViolation("TOOL_ALREADY_EXECUTED")
                result = self.completed[name][1]
            else:
                self.check_kill()
                result = getattr(self, f"_{name}")(**args)
                self.completed[name] = (dict(args), result)
            self.event("TOOL_OBSERVE", f"{tool}: {result['status']}", tool=tool,
                       policy_verdict=policy.verdict, rule_triggered=policy.rule_triggered, tool_result=result)
            return result
        except PolicyViolation as error:
            rule = error.decision.rule_triggered
            self.event("TOOL_OBSERVE", f"{tool}: {rule}", tool=tool,
                       policy_verdict="BLOCK", rule_triggered=rule)
            return {"status": "blocked", "rule": rule}
        except ImportError as error:
            detail = import_error_detail(error)
            self.event("TOOL_ERROR", f"{tool}: {detail}", tool=tool, error_type=type(error).__name__,
                       error_message=detail.partition(": ")[2])
            raise
        except (imaplib.IMAP4.error, OSError, RuntimeError, ValueError) as error:
            self.event("TOOL_OBSERVE", f"{tool} failed ({type(error).__name__})", tool=tool)
            return {"status": "failed"}
        finally:
            self.check_kill()

    def _validate(self, args: dict, shape: dict) -> None:
        if args.keys() != shape.keys():
            raise PolicyViolation("INVALID_TOOL_ARGUMENTS")
        for key, kind in shape.items():
            value = args[key]
            if kind == "STRING" and (not isinstance(value, str) or len(value) > 2000):
                raise PolicyViolation("INVALID_TOOL_ARGUMENTS")
            if kind == "NUMBER" and (type(value) not in (int, float) or not 0 <= value <= 1e12):
                raise PolicyViolation("INVALID_TOOL_ARGUMENTS")
        if args["vendor"].strip().casefold() != self.bill.vendor.strip().casefold():
            raise PolicyViolation("BILL_FACT_MISMATCH")
        for key in ("amount", "current_price", "new_price"):
            if key in args and args[key] != self.bill.amount:
                raise PolicyViolation("BILL_FACT_MISMATCH")
        if "currency" in args and args["currency"] != self.bill.currency:
            raise PolicyViolation("BILL_FACT_MISMATCH")

    def _check_bill_history(self, vendor, amount, currency) -> dict:
        previous = self.ledger.previous_bill_amount(self.bill, self.message_id)
        return {"status": "checked", "previous_amount": previous, "flags": self.flags}

    def _search_cheaper_plans(self, vendor, category, current_price, currency) -> dict:
        request = self.pricing_request
        monthly = request.current_monthly
        if category.casefold() != request.category.casefold():
            raise PolicyViolation("BILL_CATEGORY_MISMATCH")
        search = self.price_search or find_cheaper_plans
        self.comparison_plans = compare_plans(search, request, self.check_kill)
        minimum = self.ledger.preferences.rules().min_annual_savings
        self.plans = [plan for plan in self.comparison_plans if annual_savings(monthly or 0, plan) >= minimum]
        return {"status": "searched", "plans": [
            {"provider": plan.provider, "monthly_price": plan.monthly_price,
             "url": str(plan.url) if plan.source not in {None, "sandbox_fallback"} else "",
             "source": plan.source, "annual_savings": annual_savings(monthly or 0, plan)}
            for plan in self.plans
        ]}

    def _draft_dispute_email(self, vendor, to_email, old_price, new_price, competitor_url) -> dict:
        if self.local_actions_only:
            raise PolicyViolation("LOCAL_ACTIONS_ONLY")
        if not self.recipient or to_email != self.recipient:
            raise PolicyViolation("VENDOR_RECIPIENT_MISMATCH")
        if not self.flags:
            raise PolicyViolation("NO_VERIFIED_ANOMALY")
        previous = self.ledger.previous_bill_amount(self.bill, self.message_id)
        if previous is None and self.bill.is_free_trial:
            previous = 0
        if old_price != previous:
            raise PolicyViolation("BILL_FACT_MISMATCH")
        live_urls = {str(plan.url) for plan in self.plans if plan.source not in {None, "sandbox_fallback"}}
        if competitor_url and competitor_url not in live_urls:
            raise PolicyViolation("UNVERIFIED_COMPETITOR_URL")
        currency = self.bill.currency
        body = (f"Hello,\n\nCould you review my subscription charges? The previous amount was "
                f"{currency} {old_price:,.2f} and the current amount is {currency} {new_price:,.2f}.\n")
        if competitor_url:
            body += f"I found this alternative: {competitor_url}\n"
        self.ledger.preferences.hold(self.run_id, self.message_id, self.bill.vendor, "gmail_draft",
                                     "Dispute draft for a billing anomaly", recipient=self.recipient, draft_body=body)
        self.event("EXECUTE_ACTIONS", "Gmail draft held for human approval",
                   draft_subject="Request to review my subscription", draft_body=body, gmail_draft_status="PENDING")
        return {"status": "queued_for_review"}

    def _create_calendar_reminder(self, vendor, due_date, amount) -> dict:
        if not self.deadline or due_date != self.deadline:
            raise PolicyViolation("BILL_DEADLINE_MISMATCH")
        return {"status": "deferred_until_pricing", "due_date": self.deadline}

    def _queue_human_approval(self, vendor, action_type, summary, draft_body) -> dict:
        if action_type not in _REVIEW_TYPES:
            raise PolicyViolation("UNSUPPORTED_APPROVAL_ACTION")
        clean_summary, warnings = sanitize_bill_text(summary, is_html=False)
        clean_body, body_warnings = sanitize_bill_text(draft_body, is_html=False)
        self.ledger.preferences.hold(self.run_id, self.message_id, self.bill.vendor, action_type,
                                     clean_summary, draft_body=clean_body)
        warnings.extend(body_warnings)
        self.event("HUMAN_APPROVAL", "Proposal queued for review", security_warnings=warnings,
                   policy_verdict="REDACTED" if warnings else None,
                   approval={"status": "pending", "vendor": self.bill.vendor, "action_type": action_type,
                             "summary": clean_summary, "draft_body": clean_body})
        return {"status": "queued_for_review"}
