"""Format Telegram reports from validated bills and their persisted outcomes."""

from html import escape
from pathlib import PureWindowsPath
from sqlite3 import Error as SQLiteError
from urllib.parse import urlsplit

from src.egress import scrub_outbound_text
from src.policy import PolicyViolation
from src.reminder_schedule import valid_offer_url
from src.reports import build_report, mark_alert_sent, reports_for_run
from src.stop import stopped
from src.telegram_api import GMAIL_DRAFTS_BUTTON, TelegramError, report_markup, report_payloads, send_report_message, telegram_settings


_ALERT_LABELS = {
    "DUPLICATE_CHARGE": "Duplicate Charge Detected",
    "MONTHLY_BUDGET_EXCEEDED": "Monthly Budget Exceeded",
    "PRICE_HIKE": "Price Hike Detected",
    "FREE_TRIAL_EXPIRING": "Free Trial Expiring Soon",
    "UNKNOWN_VENDOR_REVIEW": "Unknown Vendor Under Review",
}


def _text(value: str) -> str:
    return escape(" ".join(scrub_outbound_text(str(value))[0].splitlines()))


def _money(amount: float, currency: str) -> str:
    return f"{_text(currency)} {amount:,.2f}".strip()


def _alternatives(report: dict) -> list[dict]:
    return [plan for plan in report["cheaper_plans"]
            if plan["annual_savings"] > 0 and valid_offer_url(plan.get("url") or "")]


def _action_lines(actions: dict, trial: bool, alternatives: list[dict], completed: bool) -> list[str]:
    calendar = actions.get("calendar_status") or "Not added"
    if actions.get("google_event_id") or actions.get("reminder_filename"):
        kind = "cancel" if trial else "payment"
        when = actions.get("reminder_date")
        calendar = f"Added {kind} reminder" + (f" ({when})" if when else "")
    draft = "Not created" if trial or alternatives or not completed else "Not needed"
    if actions.get("gmail_draft_id") or actions.get("gmail_draft_status") == "SAVED":
        kind = "Cancellation" if trial else "Rate-match / switch"
        draft = f"{kind} draft saved (unsent)"
    return [f"• Calendar: {_text(calendar)}", f"• Gmail Draft: {draft}"]


def render_report(report: dict, *, notice: str = "") -> str:
    bill, actions = report["bill"], report["actions_taken"]
    status, stage = report["status"], report.get("blocked_stage")
    trial = bill.get("is_free_trial") or "FREE_TRIAL_EXPIRING" in report["anomalies"]["flags"]
    alternatives = _alternatives(report)
    if status == "FAILED":
        header = "❌", "Run Failed"
    elif status == "BLOCKED":
        header = ("🛡️", "Trap Blocked") if stage == "FIREWALL_SCAN" else ("🛑", "Run Blocked")
    elif trial:
        header = "⚠️", "Free Trial Expiring"
    elif alternatives:
        header = "💰", "Savings Found"
    else:
        header = "✅", "Bill Logged"
    icon, title = header
    lines = [f"{icon} <b>BillGate · {title}</b>", "", "<b>Bill Summary</b>",
             f"<b>{_text(bill['vendor'][:400])}</b>"]
    completed = status == "COMPLETED"
    currency = bill.get("currency", "")
    if completed:
        lines.append(f"• Plan: {_text((bill.get('plan_name') or '—')[:400])}")
        if bill.get("amount") is not None:
            amount_label = "Post-trial charge" if trial else "Amount"
            lines.append(f"• {amount_label}: <b>{_money(bill['amount'], currency)}</b>")
        due = (bill.get("trial_end_date") if trial else None) or bill.get("renewal_date")
        date_label = "Trial ends" if trial else "Due/Renewal Date"
        lines.append(f"• {date_label}: {_text(due or '—')}")
        if flags := report["anomalies"]["flags"]:
            formatted_alerts = ", ".join(
                _ALERT_LABELS.get(flag, flag.replace("_", " ").title()) for flag in flags
            )
            lines.append(f"• ⚠️ Alerts: <b>{_text(formatted_alerts)}</b>")
        lines.extend(["", "<b>Cheaper Alternatives</b>"])
        for plan in alternatives:
            href = _text(plan["url"])
            name = f"{_text(plan['provider'][:150])} · {_text(plan['plan_name'][:300])}"
            label = f'<a href="{href}"><b>{name}</b></a>' if len(href) <= 1500 else f"<b>{name}</b>"
            monthly = _money(plan["monthly_price"], currency)
            annual = _money(plan["annual_savings"], currency)
            reference = " · Reference price" if plan.get("source") in {None, "sandbox_fallback"} else ""
            lines.append(f"• {label} — {monthly}/mo (Save {annual}/yr){reference}")
        if not alternatives:
            lines.append("• No cheaper comparable plan recorded.")
    else:
        lines.append(f"Failed At: {_text(stage or 'Unknown stage')}")
        reason, _ = scrub_outbound_text(report.get("blocked_reason") or "No detail recorded")
        reason = " ".join(reason.splitlines())
        if status == "BLOCKED":
            security = report.get("security_report", {})
            warnings = [*security.get("firewall_warnings", []), *security.get("math_warnings", [])]
            reason += "".join(f" · {' '.join(scrub_outbound_text(warning)[0].splitlines())}" for warning in warnings)
        chunks = [escape(reason[start:start + 450]) for start in range(0, len(reason), 450)]
        lines.extend(["Reason: " + (chunks[0] if chunks else ""), *chunks[1:]])
    if notice:
        lines.extend(["", f"ℹ️ <b>Notice:</b> {_text(notice[:400])}"])
    model = report.get("llm_model") if report.get("llm_used") else "Local Rule Fallback"
    filename = PureWindowsPath(report.get("trace_file") or "unavailable").name
    lines.extend(["", "<b>Actions Taken</b>", *_action_lines(actions, trial, alternatives, completed),
                  "", "<b>Run Metrics</b>", f"• Model: {_text((model or 'Local Rule Fallback')[:300])}",
                  f"• Usage: {report.get('tokens_used', 0):,} tokens · ${report.get('cost_usd', 0):.6f}",
                  "• Guardrails: MAX_AUTO_SPEND=0 · DRAFT_ONLY", f"• Trace: <code>{_text(filename)}</code>"])
    return "\n".join(lines)


def report_keyboard(report: dict, existing: dict | None = None, *, allow_approval: bool = True) -> dict:
    rows = list((existing or {}).get("inline_keyboard", []))
    if allow_approval and (approval := report.get("approval_id")):
        label = "✅ Approve & Create Draft" if report.get("approval_type") == "gmail_draft" else "✅ Approve Review"
        rows.append([{"text": label, "callback_data": f"approve:{approval}"},
                     {"text": "❌ Dismiss", "callback_data": f"dismiss:{approval}"}])
    actions = report["actions_taken"]
    url = actions.get("google_calendar_url")
    if url:
        try:
            address = urlsplit(url)
            calendar = (address.netloc == "calendar.google.com" or
                        (address.netloc == "www.google.com" and address.path.startswith("/calendar/")))
            if address.scheme == "https" and calendar:
                rows.append([{"text": "Open Calendar", "url": url}])
        except ValueError:
            pass
    if actions.get("gmail_draft_id") or actions.get("gmail_draft_status") == "SAVED":
        rows.append([GMAIL_DRAFTS_BUTTON])
    return report_markup(rows)


def outcome_without_bill(trace, events: list[dict], status: int) -> dict:
    latest = events[-1] if events else {}
    model = next((event["llm_model"] for event in reversed(events) if event.get("llm_model")), None)
    detail = next((event for event in reversed(events) if event["state"] in {"FAILED", "BILL_BLOCKED"}), latest)
    return build_report(
        None, [], None, events, trace.path, status="FAILED" if status else "COMPLETED",
        blocked_stage=detail.get("blocked_stage", "INGEST"), blocked_reason=detail.get("detail"),
        tokens_used=latest.get("tokens_used", 0), cost_usd=latest.get("cost_usd", 0),
        llm_used=bool(model), llm_model=model or "Local Rule Fallback",
    ).model_dump(mode="json")


def notify_run(guard, *, failure: dict | None = None) -> None:
    from src.mock_scenarios import scenario_for

    if guard.local_actions_only:
        guard._event("telegram_skipped", "Local actions only", reason="local_actions_only")
        return
    if not guard.notify_telegram or not (settings := telegram_settings()) or stopped(guard.kill_flag):
        return
    token, chat_id = settings
    try:
        reports = reports_for_run(guard.ledger.path, guard.run_id)
        if failure and not any(report["status"] == "FAILED" for report in reports):
            events = [*guard.report_events, failure]
            reports.append(outcome_without_bill(guard.audit, events, status=1))
        if not reports:
            return
        delivered = False
        for report in reports:
            if scenario_for(report.get("id"), "trap"):
                guard._event("telegram_skipped", "Local security test", reason="local_security_test")
                continue
            keyboard = report_keyboard(report)
            for data in report_payloads(chat_id, render_report(report), keyboard):
                if stopped(guard.kill_flag):
                    return
                send_report_message(token, data)
            if report.get("id"):
                mark_alert_sent(guard.ledger.path, guard.run_id, report["id"])
            delivered = True
        if not delivered:
            return
        detail = "Telegram report delivered"
    except (OSError, SQLiteError, TelegramError, PolicyViolation) as error:
        detail = f"Telegram report delivery failed ({type(error).__name__})"
    guard._event("TELEGRAM_DELIVERY", detail)
