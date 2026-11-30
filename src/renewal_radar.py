"""Proactive Renewal Radar: catches silent auto-renewals & expiring trials from SQLite history."""

import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path


def scan_upcoming_renewals(
    db_path: Path, *, today: date | None = None, renewal_window_days: int = 14, trial_window_days: int = 7,
) -> dict:
    """Sweep recorded bills for upcoming renewals and trials even when no new email arrives."""
    now = today or datetime.now(UTC).date()
    if not db_path.exists():
        return {"upcoming": [], "summary": "No bills recorded yet.", "count": 0}

    upcoming: list[dict] = []
    with closing(sqlite3.connect(db_path)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='bills' AND type='table'").fetchone():
            return {"upcoming": [], "summary": "No bills recorded yet.", "count": 0}
        rows = conn.execute(
            """
            SELECT vendor, plan_name, amount, currency, billing_cycle, renewal_date, is_free_trial, trial_end_date
            FROM (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY lower(vendor), lower(coalesce(plan_name, '')), currency
                    ORDER BY created_at DESC, id DESC
                ) AS latest
                FROM bills
                WHERE message_id NOT LIKE 'seed:%'
            ) WHERE latest = 1
            """
        ).fetchall()

    for vendor, plan, amount, currency, cycle, renewal_raw, is_trial, trial_raw in rows:
        deadline_raw = trial_raw if (is_trial and trial_raw) else renewal_raw
        if not deadline_raw:
            continue
        try:
            deadline = date.fromisoformat(str(deadline_raw)[:10])
        except ValueError:
            continue
        days_left = (deadline - now).days
        limit = trial_window_days if is_trial else renewal_window_days
        if 0 <= days_left <= limit:
            upcoming.append({
                "vendor": vendor,
                "plan_name": plan or "Recurring plan",
                "amount": amount,
                "currency": currency,
                "billing_cycle": cycle,
                "deadline": deadline.isoformat(),
                "days_left": days_left,
                "kind": "TRIAL_CONVERSION" if is_trial else "AUTO_RENEWAL",
                "urgency": "HIGH" if days_left <= 3 else "MEDIUM",
            })

    upcoming.sort(key=lambda item: (item["days_left"], -item["amount"]))
    if not upcoming:
        summary = f"No silent renewals or trials due within the next {renewal_window_days} days."
    else:
        summary = f"{len(upcoming)} upcoming renewal/trial event(s) within {renewal_window_days} days."
    return {"upcoming": upcoming, "summary": summary, "count": len(upcoming)}
