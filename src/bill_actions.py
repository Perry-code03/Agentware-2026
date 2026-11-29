"""Apply the deterministic pricing and delivery path used without Gemini."""

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from src.actions import create_ics_reminder, send_webhook_alert
from src.extraction import GeminiError
from src.planner import run_plan
from src.policy import GMAIL_DRAFTS, PolicyViolation
from src.pricing import annual_savings, bill_category, monthly_equivalent, plan_offers, summarize_plans
from src.reports import build_report, save_report
from src.schemas import BillRecord, CompetitorPlan
from src.tools import BillTools
from src.mock_portal import stage_switch_form

if TYPE_CHECKING:
    from src.agent import BillGuard


_DRAFT_SUBJECT = "Request to review my subscription"


def finish_bill(agent: "BillGuard", bill: BillRecord, flags: list[str], message_id: str,
                count: int, price_search: Callable, *, sandbox: bool = False) -> None:
    previous = agent.ledger.previous_bill_amount(bill, message_id)
    try:
        _ensure_reminder(agent, bill)
        if "FREE_TRIAL_EXPIRING" in flags and (
            agent.local_actions_only or bill.vendor.strip().casefold() not in agent.contacts
        ):
            _queue_local_cancellation(agent, bill, flags, message_id)
        if sandbox or agent.offline_extraction:
            run_standard_actions(agent, bill, flags, message_id, price_search, sandbox=sandbox)
        else:
            try:
                run_gemini_actions(agent, bill, flags, message_id, count)
            except (GeminiError, PolicyViolation):
                agent._event("PLANNER_FALLBACK", "Continuing verified bill actions in code")
                run_standard_actions(agent, bill, flags, message_id, price_search, sandbox=sandbox)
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
    best = next((o for o in offers if o["annual_savings"] >= minimum), None)
    if best and agent._authorize("stage_sandbox_switch"):
        agent._check_kill()
        staged = stage_switch_form(
            Path(agent.ledger.path),
            run_id=agent.run_id, message_id=message_id,
            vendor=bill.vendor,
            current_plan=bill.plan_name or "Current plan",
            current_monthly=monthly_equivalent(bill) or bill.amount,
            target_provider=best["provider"],
            target_plan=best["plan_name"],
            target_monthly=best["monthly_price"],
            currency=bill.currency,
            annual_savings=best["annual_savings"],
        )
        agent._event("SWITCH_FORM_STAGED", f"Pre-filled switch to {best['provider']} (paused before Submit/Pay)",
                     policy_verdict="DRAFT_ONLY", rule_triggered="MAX_AUTO_SPEND_ZERO", staged_switch=staged)
    return summary


def run_standard_actions(
    agent: "BillGuard", bill: BillRecord, flags: list[str], message_id: str,
    price_search: Callable[[str, str, float, str], list[CompetitorPlan]], *, sandbox: bool = False,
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
        _queue_dispute(agent, bill, flags, message_id, sandbox=sandbox)
    if not sandbox:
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


def _queue_dispute(agent: "BillGuard", bill: BillRecord, flags: list[str], message_id: str, *, sandbox=False) -> None:
    agent._check_kill()
    if not agent._authorize("save_gmail_draft", vendor=bill.vendor, mailbox=GMAIL_DRAFTS):
        return
    offers = [offer for event in agent.report_events for offer in event.get("comparison_plans", [])]
    best_live = max((offer for offer in offers if offer.get("source") in {"keenable", "ddgs", "keenable_public"}),
                    key=lambda offer: offer["annual_savings"], default=None)
    body = _draft_body(bill, flags, previous=agent.ledger.previous_bill_amount(bill, message_id), best_offer=best_live)
    agent.ledger.preferences.hold(
        agent.run_id, message_id, bill.vendor, "mock_gmail_draft" if sandbox else "gmail_draft", "Draft for review",
        recipient=agent.contacts[bill.vendor.strip().casefold()], draft_body=body,
    )
    agent._event("EXECUTE_ACTIONS", "Gmail draft held for human approval",
                 draft_subject=_DRAFT_SUBJECT, draft_body=body, gmail_draft_status="PENDING")


def _draft_body(
    bill: BillRecord, flags: list[str], *, previous: float | None = None, best_offer: dict | None = None,
) -> str:
    if "FREE_TRIAL_EXPIRING" in flags:
        due = f" before {bill.trial_end_date.isoformat()}" if bill.trial_end_date else ""
        return (
            f"Hello {bill.vendor} Support,\n\n"
            f"Please cancel my free trial{due} so it does not auto-renew at "
            f"{bill.currency} {bill.amount:,.2f}, and reply with written confirmation.\n\nThank you.\n"
        )
    parts = [f"Hello {bill.vendor} Support,\n\nMy {bill.billing_cycle} bill is {bill.currency} {bill.amount:,.2f}."]
    if previous and previous > 0 and "PRICE_HIKE" in flags:
        pct = ((bill.amount - previous) / previous) * 100
        parts.append(f"This is a +{pct:.1f}% increase from my prior bill of {bill.currency} {previous:,.2f}.")
    elif "DUPLICATE_CHARGE" in flags:
        parts.append("This appears to be a duplicate charge within the last 7 days. Please investigate and refund.")
    elif "USAGE_SPIKE" in flags:
        parts.append("My billed usage jumped unusually this cycle—could you verify the meter reading and unit tariff?")
    if best_offer and best_offer.get("source") not in (None, "sandbox_fallback"):
        parts.append(
            f"I found a comparable plan from {best_offer['provider']} at "
            f"{bill.currency} {best_offer['monthly_price']:,.2f}/month ({best_offer['url']}), "
            f"saving ~{bill.currency} {best_offer['annual_savings']:,.2f}/year."
        )
    parts.append("Could you match a lower retention rate or explain these charges?\n\nThank you.\n")
    return " ".join(parts)
