"""Seed a previous billing cycle in a local database."""

import argparse
from datetime import UTC, datetime, timedelta

from src.ledger import Ledger
from src.schemas import BillRecord, RawEmail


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
