"""Apply the deterministic pricing and delivery path used without Gemini."""

from collections.abc import Callable
from typing import TYPE_CHECKING

from src.actions import create_ics_reminder, send_webhook_alert
from src.extraction import GeminiError
from src.planner import run_plan
from src.policy import GMAIL_DRAFTS
from src.plan_comparison import (
    PlanSearch, annual_savings, build_plan_search, monthly_equivalent, plan_offers, summarize_plans,
)
from src.pricing import compare_plans, fallback_plans
from src.reminder_schedule import (
    CHEAPER_ALTERNATIVE_FOUND, CALENDAR_SKIPPED, online_offer, reminder_schedule, reminder_skipped,
)
from src.schemas import BillRecord, CompetitorPlan
from src.tools import BillTools

if TYPE_CHECKING:
    from src.agent import BillGuard


_DRAFT_SUBJECT = "Request to review my subscription"


def finish_bill(agent: "BillGuard", bill: BillRecord, flags: list[str], message_id: str,
                count: int, price_search: Callable) -> None:
    search = build_plan_search(bill, user_city=agent.ledger.preferences.rules().user_city)
    if agent.offline_extraction or not agent.policy.is_vendor_allowed(bill.vendor):
        if "FREE_TRIAL_EXPIRING" in flags and (
            agent.local_actions_only or not agent.contacts.get(bill.vendor.strip().casefold())
        ):
            _queue_local_cancellation(agent, bill, flags, message_id)
        plans = run_standard_actions(agent, bill, flags, message_id, price_search, search)
    else:
        try:
            plans = run_gemini_actions(agent, bill, flags, message_id, count, search)
        except GeminiError:
            agent._event("PLANNER_FALLBACK", "Continuing verified bill actions in code")
            plans = run_standard_actions(agent, bill, flags, message_id, price_search, search)
    if not any(event.get("draft_body") for event in agent.report_events) and any(
        flag in flags for flag in ("PRICE_HIKE", "FREE_TRIAL_EXPIRING")
    ):
        agent._event("DRAFT_PREVIEW", "A local draft preview is available.", draft_subject=_DRAFT_SUBJECT,
                     draft_body=_draft_body(bill, flags), gmail_draft_status="PREVIEW_ONLY")
    monthly = monthly_equivalent(bill) or 0
    online_alternative = any(plan.currency == bill.currency and 0 <= plan.monthly_price < monthly
                             and online_offer(plan.source, str(plan.url)) for plan in plans)
    if reminder_skipped(bill, online_alternative):
        agent._event("ics_calendar_skipped", CALENDAR_SKIPPED, reason=CHEAPER_ALTERNATIVE_FOUND)
        agent._event("google_calendar_skipped", CALENDAR_SKIPPED, reason=CHEAPER_ALTERNATIVE_FOUND)
        return
    _ensure_reminder(agent, bill)
    if not agent.local_actions_only:
        from src.watcher import mail_mode

        if mail_mode() == "real":
            from src.google_sync import create_calendar_reminder

            agent._check_kill()
            create_calendar_reminder(bill, agent.run_id, db=agent.ledger.path,
                                     kill_flag=agent.kill_flag, emit=agent._event)
            agent._check_kill()


def run_gemini_actions(agent: "BillGuard", bill: BillRecord, flags: list[str],
                       message_id: str, count: int, search: PlanSearch) -> list[CompetitorPlan]:
    tools = BillTools(bill, agent.ledger, message_id, flags, agent.policy,
                      agent.contacts, agent._check_kill, agent._event,
                      agent.local_actions_only, agent.run_id,
                      price_search=fallback_plans if agent.offline_pricing else None, plan_search=search)
    run_plan(agent.extractor, tools, count)
    if flags and "draft_dispute_email" not in tools.completed and not agent.local_actions_only:
        _queue_dispute(agent, bill, flags, message_id)
    if "search_cheaper_plans" not in tools.completed:
        tools.call("search_cheaper_plans", {"vendor": bill.vendor, "category": search.category,
                                          "current_price": bill.amount, "currency": bill.currency})
    summary = _publish_comparison(agent, bill, flags, message_id, tools.comparison_plans)
    _deliver_alert(agent, message_id, summary)
    return tools.comparison_plans


def _ensure_reminder(agent: "BillGuard", bill: BillRecord) -> None:
    agent._check_kill()
    if (schedule := reminder_schedule(bill)) and agent._authorize("create_ics_reminder"):
        if path := create_ics_reminder(bill, directory=agent.reminder_dir):
            agent._event("EXECUTE_ACTIONS", f"Reminder written to {path}", reminder_path=str(path.resolve()),
                         reminder_date=schedule[1].isoformat())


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
    price_search: Callable[[PlanSearch], list[CompetitorPlan]], search: PlanSearch,
) -> list[CompetitorPlan]:
    agent._state("FIND_CHEAPER_PLANS")
    decision = agent.policy.check_action("find_cheaper_plans")
    agent._event("FIND_CHEAPER_PLANS", "Price lookup", policy_verdict=decision.verdict)
    monthly = search.current_monthly
    plans = compare_plans(price_search, search, agent._check_kill)
    summary = _publish_comparison(agent, bill, flags, message_id, plans)

    agent._state("POLICY_CHECK")
    draft = False
    if not agent.local_actions_only and agent.contacts.get(bill.vendor.strip().casefold()):
        if flags or any(annual_savings(monthly or 0, plan) >= agent.ledger.preferences.rules().min_annual_savings
                        for plan in plans):
            draft = agent._authorize("save_gmail_draft", vendor=bill.vendor, mailbox=GMAIL_DRAFTS)
    agent._state("EXECUTE_ACTIONS")
    agent._check_kill()
    if draft:
        _queue_dispute(agent, bill, flags, message_id)
    _deliver_alert(agent, message_id, summary)
    return plans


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
    if not agent.contacts.get(bill.vendor.strip().casefold()):
        return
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
