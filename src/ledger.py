"""Store processed bills and check them against SQLite history."""

import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from src.reset_records import reset_records
from src.vendor_store import SCHEMA as VENDOR_SCHEMA, VendorStore, configured_vendor_contacts, seed_vendors
from src.intake_jobs import IntakeJobs, SCHEMA as INTAKE_SCHEMA
from src.preferences import SCHEMA as PREFERENCES_SCHEMA, Preferences, read_rules
from src.reports import REPORT_SCHEMA
from src.schemas import BillRecord, RawEmail
from src.vendor_norm import canonical_vendor
from src.currency_fx import monthly_amount

_SCHEMA = """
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
    renewal_date TEXT,
    is_free_trial INTEGER NOT NULL DEFAULT 0,
    trial_end_date TEXT,
    support_email TEXT,
    anomaly_flag TEXT,
    invoice_ref TEXT,
    created_at TEXT NOT NULL
);
"""


class Ledger(VendorStore):
    def __init__(self, path: str | Path = "billguard.db", *, vendor_db: str | Path | None = None) -> None:
        self.path = path
        super().__init__(self._connect)
        with closing(self._connect()) as connection, connection:
            connection.executescript(_SCHEMA + PREFERENCES_SCHEMA + REPORT_SCHEMA + INTAKE_SCHEMA + VENDOR_SCHEMA)
            connection.execute("BEGIN IMMEDIATE")
            if "invoice_ref" not in {row[1] for row in connection.execute("PRAGMA table_info(bills)")}:
                connection.execute("ALTER TABLE bills ADD COLUMN invoice_ref TEXT")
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
        connection.create_function("vendor_key", 1, canonical_vendor, deterministic=True)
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
                            ORDER BY created_at DESC, id DESC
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
                "SELECT 1 FROM processed_messages WHERE message_id=? AND message_id NOT IN (SELECT message_id FROM bill_followups)", (message_id,)
            ).fetchone() is not None

    def previous_bill_amount(self, bill: BillRecord, message_id: str) -> float | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT prior.amount FROM bills AS prior
                JOIN bills AS current ON current.message_id = ?
                WHERE vendor_key(prior.vendor) = vendor_key(?) AND prior.currency = ?
                  AND prior.billing_cycle = ? COLLATE NOCASE
                  AND (prior.plan_name IS NULL OR current.plan_name IS NULL OR prior.plan_name = current.plan_name COLLATE NOCASE)
                  AND (prior.created_at, prior.id) < (current.created_at, current.id)
                ORDER BY prior.created_at DESC, prior.id DESC LIMIT 1
                """,
                (message_id, bill.vendor.strip(), bill.currency, bill.billing_cycle.strip()),
            ).fetchone()
        return row[0] if row else None

    def detect_anomalies(self, bill: BillRecord, *, today: date | None = None) -> list[str]:
        """Compare a candidate bill against stored history without recording it."""
        with closing(self._connect()) as connection:
            return self._detect(connection, bill, today or datetime.now(UTC).date())

    def _detect(self, connection: sqlite3.Connection, bill: BillRecord, today: date) -> list[str]:
        matched_prior = connection.execute(
            """
            SELECT vendor, amount, billing_cycle, created_at FROM bills
            WHERE vendor_key(vendor) = ? AND currency = ? AND substr(created_at, 1, 10) <= ?
              AND (plan_name IS NULL OR ? IS NULL OR plan_name = ? COLLATE NOCASE)
            ORDER BY created_at DESC, id DESC
            """,
            (canonical_vendor(bill.vendor), bill.currency, today.isoformat(), bill.plan_name, bill.plan_name),
        ).fetchall()
        previous = matched_prior[0] if matched_prior else None
        week_ago = (today - timedelta(days=7)).isoformat()
        duplicate = any(
            Decimal(str(r[1])) == Decimal(str(bill.amount)) and str(r[3])[:10] >= week_ago
            for r in matched_prior
        )

        rules = read_rules(connection)
        multiplier = 1 + Decimal(str(rules.hike_alert_pct)) / 100
        flags = []
        if previous:
            cur_monthly = monthly_amount(bill.amount, bill.billing_cycle)
            prev_monthly = monthly_amount(previous[1], previous[2])
            if cur_monthly is not None and prev_monthly is not None:
                if cur_monthly > prev_monthly * multiplier:
                    flags.append("PRICE_HIKE")
            elif Decimal(str(bill.amount)) > Decimal(str(previous[1])) * multiplier:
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
                VALUES (?, ?, ?, ?) ON CONFLICT(message_id) DO NOTHING
                """,
                (email.message_id, email.sender, email.subject, created_at),
            )
            if not inserted.rowcount:
                return None

            flags = self._detect(connection, bill, timestamp.date())
            if invoice_ref and "DUPLICATE_CHARGE" not in flags and connection.execute(
                "SELECT 1 FROM bills WHERE vendor=? COLLATE NOCASE AND invoice_ref=? COLLATE NOCASE",
                (bill.vendor.strip(), invoice_ref),
            ).fetchone():
                flags.append("DUPLICATE_CHARGE")
            if block_duplicates and "DUPLICATE_CHARGE" in flags:
                return flags
            connection.execute(
                """
                INSERT INTO bills (
                    message_id, vendor, plan_name, amount, currency, billing_cycle, renewal_date,
                    is_free_trial, trial_end_date, support_email, anomaly_flag, created_at, invoice_ref
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    email.message_id, bill.vendor.strip(), bill.plan_name, bill.amount,
                    bill.currency, bill.billing_cycle.strip(),
                    bill.renewal_date.isoformat() if bill.renewal_date else None,
                    bill.is_free_trial, bill.trial_end_date.isoformat() if bill.trial_end_date else None,
                    bill.support_email, ",".join(flags) or None, created_at, invoice_ref,
                ),
            )
            if defer_completion:
                connection.execute("INSERT INTO bill_followups (message_id,bill_json,flags) VALUES (?,?,?)",
                                   (email.message_id, bill.model_dump_json(), ",".join(flags)))
        return flags

    def record_disposition(self, email: RawEmail, *, redact_metadata: bool = False) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "INSERT OR IGNORE INTO processed_messages VALUES (?,?,?,?)",
                (email.message_id, None if redact_metadata else email.sender,
                 None if redact_metadata else email.subject, datetime.now(UTC).isoformat()),
            )


def read_burn(db: Path) -> dict[str, dict[str, float]]:
    return Ledger(db).burn_rate() if db.exists() else {}


if __name__ == "__main__":
    from src.seed_history import main

    main()
