"""Chronological price comparisons shared by the ledger and stored bill reports."""

import json
from decimal import Decimal
from typing import NamedTuple


BILL_DATE_COLUMN = "TEXT AS (coalesce(nullif(invoice_date,''), nullif(renewal_date,''), substr(created_at,1,10))) VIRTUAL"


class PriceComparison(NamedTuple):
    message_id: str
    amount: float
    flags: str | None
    previous_amount: float | None


def _previous_id(*columns):
    prior = ", ".join(f"p.{field}" for field in columns)
    current = ", ".join(f"c.{field}" for field in columns)
    descending = ", ".join(f"p.{field} DESC" for field in columns)
    return f"""(SELECT p.id FROM bills p
        WHERE p.vendor = c.vendor COLLATE NOCASE AND p.currency = c.currency
          AND p.billing_cycle = c.billing_cycle COLLATE NOCASE
          AND (p.plan_name IS NULL OR c.plan_name IS NULL OR p.plan_name = c.plan_name COLLATE NOCASE)
          AND ({prior}) < ({current})
        ORDER BY {descending} LIMIT 1)"""


_PREVIOUS = _previous_id("bill_date", "created_at", "id")
_COMPARISONS = f"""SELECT c.message_id, c.amount, c.anomaly_flag, previous.amount FROM bills c
                   LEFT JOIN bills previous ON previous.id = {_PREVIOUS}"""


def candidate_previous(connection, bill, bill_date, created_at):
    row = connection.execute(f"""
        WITH candidate(id, vendor, plan_name, currency, billing_cycle, bill_date, created_at) AS (
            SELECT coalesce(max(id),0)+1, ?, ?, ?, ?, ?, ? FROM bills
        )
        SELECT previous.amount FROM candidate c JOIN bills previous ON previous.id = {_PREVIOUS}
        """, (bill.vendor.strip(), bill.plan_name, bill.currency, bill.billing_cycle.strip(), bill_date, created_at)
    ).fetchone()
    return row[0] if row else None


def stored_comparison(connection, message_id) -> PriceComparison | None:
    row = connection.execute(_COMPARISONS + " WHERE c.message_id=?", (message_id,)).fetchone()
    return PriceComparison(*row) if row else None


def is_price_hike(amount, previous, threshold):
    return previous is not None and Decimal(str(amount)) > Decimal(str(previous)) * (1 + Decimal(str(threshold)) / 100)


def price_hike_pct(amount, previous):
    return round((amount - previous) / previous * 100, 2) if previous and amount > previous else None


def _hike_flags(flags, hike):
    other = [flag for flag in flags if flag != "PRICE_HIKE"]
    return ["PRICE_HIKE", *other] if hike else other


def update_report_price(anomalies, amount, previous, hike):
    anomalies.update(previous_amount=previous, price_hike_pct=price_hike_pct(amount, previous),
                     flags=_hike_flags(anomalies["flags"], hike))


def _reconcile(connection, comparisons, threshold):
    for message_id, amount, saved_flags, previous in comparisons:
        hike = is_price_hike(amount, previous, threshold)
        flags = _hike_flags(saved_flags.split(",") if saved_flags else [], hike)
        connection.execute("UPDATE bills SET anomaly_flag=? WHERE message_id=?", (",".join(flags) or None, message_id))
        connection.execute("UPDATE bill_followups SET flags=? WHERE message_id=?", (",".join(flags), message_id))
        row = connection.execute("SELECT payload FROM bill_reports WHERE message_id=?", (message_id,)).fetchone()
        if row:
            payload = json.loads(row[0])
            update_report_price(payload["anomalies"], amount, previous, hike)
            connection.execute("UPDATE bill_reports SET payload=? WHERE message_id=?", (json.dumps(payload), message_id))


def reconcile_successors(connection, bill_id, threshold):
    # A plan-less baseline can become the predecessor of several named plans.
    rows = connection.execute(_COMPARISONS + """
        JOIN bills added ON added.id=?
        WHERE c.vendor=added.vendor COLLATE NOCASE AND c.currency=added.currency
          AND c.billing_cycle=added.billing_cycle COLLATE NOCASE
          AND (c.bill_date, c.created_at, c.id) > (added.bill_date, added.created_at, added.id)
          AND previous.id=added.id
        """, (bill_id,)
    ).fetchall()
    _reconcile(connection, rows, threshold)


def initialize_history(connection):
    columns = {row[1] for row in connection.execute("PRAGMA table_xinfo(bills)")}
    for field in ("invoice_ref", "invoice_date", "trial_end_date", "support_email"):
        if field not in columns:
            connection.execute(f"ALTER TABLE bills ADD COLUMN {field} TEXT")
    if "bill_date" not in columns:
        connection.execute(f"ALTER TABLE bills ADD COLUMN bill_date {BILL_DATE_COLUMN}")
    connection.execute("""CREATE INDEX IF NOT EXISTS bills_price_history ON bills
        (vendor COLLATE NOCASE, currency, billing_cycle COLLATE NOCASE, bill_date, created_at, id)""")
    if "bill_date" not in columns:
        # Preserve existing decisions when the migration leaves a bill's baseline intact.
        old_previous = _previous_id("created_at", "id")
        rows = connection.execute(_COMPARISONS + f" WHERE previous.id IS NOT {old_previous}").fetchall()
        threshold, = connection.execute("SELECT hike_alert_pct FROM user_rules WHERE id=1").fetchone()
        _reconcile(connection, rows, threshold)
