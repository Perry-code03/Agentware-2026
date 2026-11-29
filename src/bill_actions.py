"""Apply the deterministic pricing and delivery path used without Gemini."""

from collections.abc import Callable
from typing import TYPE_CHECKING

from src.actions import create_ics_reminder, send_webhook_alert
from src.extraction import GeminiError
from src.planner import run_plan
from src.policy import GMAIL_DRAFTS, PolicyViolation
from src.pricing import annual_savings, bill_category, monthly_equivalent, plan_offers, summarize_plans
from src.reports import build_report, save_report
from src.schemas import BillRecord, CompetitorPlan
from src.tools import BillTools

if TYPE_CHECKING:
    from src.agent import BillGuard


_DRAFT_SUBJECT = "Request to review my subscription"


def finish_bill(agent: "BillGuard", bill: BillRecord, flags: list[str], message_id: str,
                count: int, price_search: Callable) -> None:
    previous = agent.ledger.previous_bill_amount(bill, message_id)
    try:
        _ensure_reminder(agent, bill)
        if "FREE_TRIAL_EXPIRING" in flags and (
            agent.local_actions_only or bill.vendor.strip().casefold() not in agent.contacts
        ):
            _queue_local_cancellation(agent, bill, flags, message_id)
        if agent.offline_extraction:
            run_standard_actions(agent, bill, flags, message_id, price_search)
        else:
            try:
                run_gemini_actions(agent, bill, flags, message_id, count)
            except (GeminiError, PolicyViolation):
                agent._event("PLANNER_FALLBACK", "Continuing verified bill actions in code")
                run_standard_actions(agent, bill, flags, message_id, price_search)
    except PolicyViolation as error:
        agent.report_events.append({"state": "POLICY_CHECK", "policy_verdict": "BLOCK",
                                    "rule_triggered": error.decision.rule_triggered})
        raise
    finally:
        report = build_report(bill, flags, previous, agent.report_events, agent.trace)
        if not report.actions_taken.draft_body and any(flag in flags for flag in (
            "PRICE_HIKE", "FREE_TRIAL_EXPIRING", "DUPLICATE_CHARGE",
        )):
            report.actions_taken.draft_subject = _DRAFT_SUBJECT
            report.actions_taken.draft_body = _draft_body(bill, flags)
            if report.actions_taken.gmail_draft_status == "NOT_CREATED":
                report.actions_taken.gmail_draft_status = "PREVIEW_ONLY"
        save_report(agent.ledger.path, message_id, agent.run_id, report)


def run_gemini_actions(agent: "BillGuard", bill: BillRecord, flags: list[str],
                       message_id: str, count: int) -> None:
    tools = BillTools(bill, agent.ledger, message_id, flags, agent.policy,
                      agent.contacts, agent.reminder_dir, agent._check_kill, agent._event,
                      agent.local_actions_only, agent.run_id)
    run_plan(agent.extractor, tools, count)
    if flags and "draft_dispute_email" not in tools.completed and not agent.local_actions_only:
        _queue_dispute(agent, bill, flags, message_id)
    category = bill_category(bill)
    if category and monthly_equivalent(bill) is not None and "search_cheaper_plans" not in tools.completed:
        tools.call("search_cheaper_plans", {"vendor": bill.vendor, "category": category,
                                          "current_price": bill.amount, "currency": bill.currency})
    summary = _publish_comparison(agent, bill, flags, message_id, tools.comparison_plans)
    _deliver_alert(agent, message_id, summary)


def _ensure_reminder(agent: "BillGuard", bill: BillRecord) -> None:
    agent._check_kill()
    if (bill.renewal_date or bill.trial_end_date) and agent._authorize("create_ics_reminder"):
        if path := create_ics_reminder(bill, directory=agent.reminder_dir):
            agent._event("EXECUTE_ACTIONS", f"Reminder written to {path}", reminder_path=str(path.resolve()))


def _deliver_alert(agent: "BillGuard", message_id: str, summary: str) -> None:
    if agent.local_actions_only or not agent.notify_webhook or not agent._authorize("send_webhook_alert"):
        return
    agent._check_kill()
    if not agent.ledger.jobs.claim_alert(message_id):
        agent._event("ALERT_SKIPPED", "Notification was already attempted in an earlier run")
        return
    if agent._try_delivery(send_webhook_alert, summary):
        agent._event("EXECUTE_ACTIONS", "Phone alert sent", alert_sent=True)
    agent._check_kill()


def _publish_comparison(agent: "BillGuard", bill: BillRecord, flags: list[str],
                        message_id: str, plans: list[CompetitorPlan]) -> str:
    offers = plan_offers(bill, plans)
    minimum = agent.ledger.preferences.rules().min_annual_savings
    savings = max((offer["annual_savings"] for offer in offers if offer["annual_savings"] >= minimum), default=0)
    agent.ledger.preferences.record_savings(message_id, savings)
    summary = summarize_plans(bill, flags, plans)
    agent._event("FIND_CHEAPER_PLANS", summary, comparison_plans=offers,
                 pricing_sources=sorted({plan.source for plan in plans if plan.source}))
    return summary


def run_standard_actions(
    agent: "BillGuard", bill: BillRecord, flags: list[str], message_id: str,
    price_search: Callable[[str, str, float, str], list[CompetitorPlan]],
) -> None:
    agent._state("FIND_CHEAPER_PLANS")
    decision = agent.policy.check_action("find_cheaper_plans")
    agent._event("FIND_CHEAPER_PLANS", "Price lookup", policy_verdict=decision.verdict)
    agent._check_kill()
    category = bill_category(bill)
    monthly = monthly_equivalent(bill)
    plans = price_search(bill.vendor, category, monthly, bill.currency) if category and monthly is not None else []
    summary = _publish_comparison(agent, bill, flags, message_id, plans)

    agent._state("POLICY_CHECK")
    draft = False
    if not agent.local_actions_only:
        if flags or any(annual_savings(monthly or 0, plan) >= agent.ledger.preferences.rules().min_annual_savings
                        for plan in plans):
            draft = agent._authorize("save_gmail_draft", vendor=bill.vendor, mailbox=GMAIL_DRAFTS)
    agent._state("EXECUTE_ACTIONS")
    agent._check_kill()
    if draft:
        _queue_dispute(agent, bill, flags, message_id)
    _deliver_alert(agent, message_id, summary)


def _queue_local_cancellation(agent: "BillGuard", bill: BillRecord, flags: list[str], message_id: str) -> None:
    agent._check_kill()
    body = _draft_body(bill, flags)
    agent.ledger.preferences.hold(
        agent.run_id, message_id, bill.vendor, "draft_review",
        "Cancellation draft for local review. Verify the vendor and recipient before using it.",
        draft_body=body,
    )
    agent._event("EXECUTE_ACTIONS", "Cancellation draft held for local review",
                 draft_subject="Request to cancel free trial", draft_body=body, gmail_draft_status="REVIEW_ONLY")


def _queue_dispute(agent: "BillGuard", bill: BillRecord, flags: list[str], message_id: str) -> None:
    agent._check_kill()
    if not agent._authorize("save_gmail_draft", vendor=bill.vendor, mailbox=GMAIL_DRAFTS):
        return
    body = _draft_body(bill, flags)
    agent.ledger.preferences.hold(
        agent.run_id, message_id, bill.vendor, "gmail_draft", "Draft for review",
        recipient=agent.contacts[bill.vendor.strip().casefold()], draft_body=body,
    )
    agent._event("EXECUTE_ACTIONS", "Gmail draft held for human approval",
                 draft_subject=_DRAFT_SUBJECT, draft_body=body, gmail_draft_status="PENDING")


def _draft_body(bill: BillRecord, flags: list[str]) -> str:
    if "FREE_TRIAL_EXPIRING" in flags:
        return "Hello,\n\nPlease cancel my free trial before it converts to a paid subscription and confirm by email.\n\nThank you.\n"
    reason = "Please review the charges and explain any changes." if flags else ""
    return (f"Hello,\n\nMy {bill.billing_cycle} bill is {bill.currency} {bill.amount:,.2f}. "
            f"{reason} Could you share any lower-cost plans I qualify for?\n\nThank you.\n")
