"""Store processed bills and check them against SQLite history."""

import argparse
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

from src.bill_history import BILL_DATE_COLUMN, candidate_previous, initialize_history, is_price_hike
from src.bill_history import reconcile_successors, stored_comparison
from src.reset_records import reset_records
from src.vendor_store import SCHEMA as VENDOR_SCHEMA, VendorStore, configured_vendor_contacts, seed_vendors
from src.intake_jobs import IntakeJobs, SCHEMA as INTAKE_SCHEMA
from src.preferences import SCHEMA as PREFERENCES_SCHEMA, Preferences, read_rules
from src.reports import REPORT_SCHEMA
from src.schemas import BillRecord, RawEmail

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS processed_messages (
    message_id TEXT PRIMARY KEY,
    sender TEXT,
    subject TEXT,
    processed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE REFERENCES processed_messages(message_id),
    vendor TEXT NOT NULL,
    plan_name TEXT,
    amount REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'INR',
    billing_cycle TEXT NOT NULL DEFAULT 'monthly',
    invoice_date TEXT,
    renewal_date TEXT,
    is_free_trial INTEGER NOT NULL DEFAULT 0,
    trial_end_date TEXT,
    support_email TEXT,
    anomaly_flag TEXT,
    invoice_ref TEXT,
    created_at TEXT NOT NULL,
    bill_date {BILL_DATE_COLUMN}
);
"""
_RETRYABLE_REPORTS = "SELECT message_id FROM bill_reports WHERE json_extract(payload, '$.retryable') = 1"


class Ledger(VendorStore):
    def __init__(self, path: str | Path = "billguard.db", *, vendor_db: str | Path | None = None) -> None:
        self.path = path
        super().__init__(self._connect)
        with closing(self._connect()) as connection, connection:
            connection.executescript(_SCHEMA + PREFERENCES_SCHEMA + REPORT_SCHEMA + INTAKE_SCHEMA + VENDOR_SCHEMA)
            connection.execute("BEGIN IMMEDIATE")
            initialize_history(connection)
            seed_vendors(connection, configured_vendor_contacts())
        if vendor_db is not None and Path(vendor_db).resolve() != Path(path).resolve():
            self.connect = Ledger(vendor_db)._connect
        self.preferences = Preferences(self._connect)
        self.jobs = IntakeJobs(self._connect)

    def reset_records(self, *, reminders: Path = Path("reminders"), clear_files: bool = True) -> None:
        reset_records(self._connect, reminders, clear_files=clear_files)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def burn_rate(self) -> dict[str, dict[str, float]]:
        """Project the latest recurring bill for each vendor and plan by currency."""
        factors = {
            "monthly": Decimal(12), "annual": Decimal(1), "annually": Decimal(1),
            "yearly": Decimal(1), "weekly": Decimal(52), "quarterly": Decimal(4),
        }
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT amount, currency, billing_cycle, is_free_trial FROM (
                    SELECT amount, currency, billing_cycle, is_free_trial,
                        ROW_NUMBER() OVER (
                            PARTITION BY lower(vendor), lower(coalesce(plan_name, '')), currency
                            ORDER BY bill_date DESC, created_at DESC, id DESC
                        ) AS latest
                    FROM bills
                    WHERE message_id NOT LIKE 'seed:%'
                ) WHERE latest = 1
                """
            ).fetchall()
        annual = {}
        for amount, currency, cycle, trial in rows:
            factor = factors.get(cycle.casefold())
            if not trial and factor is not None:
                annual[currency] = annual.get(currency, Decimal(0)) + Decimal(str(amount)) * factor
        return {
            currency: {"monthly": float(round(total / 12, 2)), "annual": float(round(total, 2))}
            for currency, total in sorted(annual.items())
        }

    def is_processed(self, message_id: str) -> bool:
        with closing(self._connect()) as connection:
            return connection.execute(
                "SELECT 1 FROM processed_messages WHERE message_id=? "
                "AND message_id NOT IN (SELECT message_id FROM bill_followups) "
                f"AND message_id NOT IN ({_RETRYABLE_REPORTS})", (message_id,)
            ).fetchone() is not None

    def previous_bill_amount(self, bill: BillRecord, message_id: str) -> float | None:
        with closing(self._connect()) as connection:
            row = stored_comparison(connection, message_id)
        return row.previous_amount if row else None

    def detect_anomalies(self, bill: BillRecord, *, today: date | None = None) -> list[str]:
        """Compare a candidate bill against stored history without recording it."""
        timestamp = datetime.combine(today, time.max, UTC) if today else datetime.now(UTC)
        with closing(self._connect()) as connection:
            return self._detect(connection, bill, timestamp, read_rules(connection))

    def _detect(self, connection, bill, timestamp, rules) -> list[str]:
        today = timestamp.date()
        bill_date = (bill.invoice_date or bill.renewal_date or today).isoformat()
        previous = candidate_previous(connection, bill, bill_date, timestamp.isoformat(timespec="microseconds"))
        duplicate = connection.execute(
            """SELECT 1 FROM bills WHERE vendor=? COLLATE NOCASE AND currency=? AND amount=?
               AND message_id NOT LIKE 'seed:mock-hike:%'
               AND (plan_name IS NULL OR ? IS NULL OR plan_name = ? COLLATE NOCASE)
               AND abs(julianday(bill_date) - julianday(?)) <= 7 LIMIT 1""",
            (bill.vendor.strip(), bill.currency, bill.amount, bill.plan_name, bill.plan_name, bill_date),
        ).fetchone()

        flags = []
        if is_price_hike(bill.amount, previous, rules.hike_alert_pct):
            flags.append("PRICE_HIKE")
        if duplicate:
            flags.append("DUPLICATE_CHARGE")
        if bill.is_free_trial and bill.trial_end_date:
            if 0 <= (bill.trial_end_date - today).days <= rules.trial_alert_days:
                flags.append("FREE_TRIAL_EXPIRING")
        return flags

    def record_bill(
        self, email: RawEmail, bill: BillRecord, *, recorded_at: datetime | None = None, defer_completion: bool = False,
        block_duplicates: bool = False, invoice_ref: str | None = None,
        mock_reference: tuple[date, Decimal] | None = None,
    ) -> list[str] | None:
        """Store a bill and its flags atomically. Return None for a known message."""
        timestamp = datetime.now(UTC) if recorded_at is None else recorded_at
        if timestamp.utcoffset() is None:
            raise ValueError("recorded_at must include a timezone")
        timestamp = timestamp.astimezone(UTC)
        created_at = timestamp.isoformat(timespec="microseconds")
        with closing(self._connect()) as connection, connection:
            inserted = connection.execute(
                """
                INSERT INTO processed_messages (message_id, sender, subject, processed_at)
                VALUES (?, ?, ?, ?) ON CONFLICT(message_id) DO UPDATE
                SET sender=excluded.sender, subject=excluded.subject, processed_at=excluded.processed_at
                """ + f"""
                WHERE message_id IN ({_RETRYABLE_REPORTS})
                AND NOT EXISTS (SELECT 1 FROM bills WHERE bills.message_id=excluded.message_id)
                """,
                (email.message_id, email.sender, email.subject, created_at),
            )
            if not inserted.rowcount:
                return None

            if mock_reference and candidate_previous(connection, bill, bill.invoice_date.isoformat(), created_at) is None:
                # A first-click mock hike needs history even in a freshly reset ledger.
                # This reference is excluded from bill counts, burn and duplicate charges.
                when, amount = mock_reference
                seed_id = f"seed:mock-hike:{email.message_id}"
                connection.execute("INSERT INTO processed_messages VALUES (?,NULL,?,?)",
                                   (seed_id, "Mock Gmail comparison baseline", created_at))
                connection.execute("""INSERT INTO bills
                    (message_id, vendor, plan_name, amount, currency, billing_cycle, invoice_date, created_at)
                    VALUES (?,?,?,?,?,?,?,?)""", (seed_id, bill.vendor, bill.plan_name, float(amount),
                    bill.currency, bill.billing_cycle, when.isoformat(), created_at))
            rules = read_rules(connection)
            flags = self._detect(connection, bill, timestamp, rules)
            if invoice_ref and "DUPLICATE_CHARGE" not in flags and connection.execute(
                "SELECT 1 FROM bills WHERE vendor=? COLLATE NOCASE AND invoice_ref=? COLLATE NOCASE",
                (bill.vendor.strip(), invoice_ref),
            ).fetchone():
                flags.append("DUPLICATE_CHARGE")
            if block_duplicates and "DUPLICATE_CHARGE" in flags:
                return flags
            inserted_bill = connection.execute(
                """
                INSERT INTO bills (
                    message_id, vendor, plan_name, amount, currency, billing_cycle, renewal_date,
                    is_free_trial, trial_end_date, support_email, anomaly_flag, created_at, invoice_ref, invoice_date
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    email.message_id, bill.vendor.strip(), bill.plan_name, bill.amount,
                    bill.currency, bill.billing_cycle.strip(),
                    bill.renewal_date.isoformat() if bill.renewal_date else None,
                    bill.is_free_trial, bill.trial_end_date.isoformat() if bill.trial_end_date else None,
                    bill.support_email, ",".join(flags) or None, created_at, invoice_ref,
                    bill.invoice_date.isoformat() if bill.invoice_date else None,
                ),
            )
            reconcile_successors(connection, inserted_bill.lastrowid, rules.hike_alert_pct)
            if defer_completion:
                connection.execute("INSERT INTO bill_followups (message_id,bill_json,flags) VALUES (?,?,?)",
                                   (email.message_id, bill.model_dump_json(), ",".join(flags)))
        return flags

    def record_disposition(self, email: RawEmail, *, redact_metadata: bool = False,
                           clear_retry: bool = False) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "INSERT OR IGNORE INTO processed_messages VALUES (?,?,?,?)",
                (email.message_id, None if redact_metadata else email.sender,
                 None if redact_metadata else email.subject, datetime.now(UTC).isoformat()),
            )
            if clear_retry:
                connection.execute(
                    "DELETE FROM bill_reports WHERE message_id=? AND json_extract(payload, '$.retryable')=1",
                    (email.message_id,),
                )


def read_burn(db: Path) -> dict[str, dict[str, float]]:
    return Ledger(db).burn_rate() if db.exists() else {}


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed a prior-month bill for a local demo.")
    parser.add_argument("--seed-history", required=True, action="store_true")
    parser.add_argument("--db", default="billguard.db")
    parser.add_argument("--vendor", default="Example Utility")
    parser.add_argument("--amount", type=float, default=100)
    parser.add_argument("--currency", default="INR")
    args = parser.parse_args()

    previous_month = datetime.now(UTC).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    ) - timedelta(days=1)
    bill = BillRecord(vendor=args.vendor, amount=args.amount, currency=args.currency)
    email = RawEmail(
        message_id=f"seed:{args.vendor.strip().casefold()}:{args.currency}:{previous_month:%Y-%m}",
        sender="",
        subject="Demo prior-month baseline",
        body="",
    )
    result = Ledger(args.db).record_bill(email, bill, recorded_at=previous_month)
    print("Prior-month baseline already exists." if result is None else "Seeded prior-month baseline.")


if __name__ == "__main__":
    main()
