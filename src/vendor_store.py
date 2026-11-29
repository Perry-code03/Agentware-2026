"""Persistent vendor names and explicitly configured support addresses."""

import json
import os
import re
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from dotenv import dotenv_values

from src.audit import Trace

_STANDARD = (
    "AirNet Fiber Broadband", "StreamPlus Entertainment", "TeleWave Mobile Postpaid",
    "CloudVault Pro Storage", "PulseFit Club", "Netflix", "Example Utility",
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS allowed_vendors (
    vendor_name TEXT PRIMARY KEY COLLATE NOCASE,
    support_email TEXT NOT NULL DEFAULT '',
    added_at TEXT NOT NULL
);
"""


def parse_vendor_contacts(value: str | None) -> dict[str, str]:
    contacts = json.loads(value or "{}")
    if not isinstance(contacts, dict) or any(
        not isinstance(address, str) or "@" not in address
        or any(character.isspace() or character in ",;<>" for character in address)
        for address in contacts.values()
    ):
        raise ValueError("BILLGUARD_VENDOR_CONTACTS must map vendors to single email addresses")
    return {name.strip().casefold(): address for name, address in contacts.items() if name.strip()}


def configured_vendor_contacts() -> dict[str, str]:
    value = os.getenv("BILLGUARD_VENDOR_CONTACTS")
    if value is None:
        value = dotenv_values(Path(__file__).resolve().parents[1] / ".env").get("BILLGUARD_VENDOR_CONTACTS")
    return parse_vendor_contacts(value)


def allow_and_audit(store, traces: Path, vendor: str, support_email: str = "") -> str:
    vendor = vendor.strip()
    store.add_allowed_vendor(vendor, support_email)
    Trace(traces).append("VENDOR_ALLOWLISTED", f"Allowlisted {vendor}", policy_verdict="ALLOW", vendor=vendor)
    return vendor


def seed_vendors(connection, contacts: dict[str, str]) -> None:
    connection.executemany(
        "INSERT OR IGNORE INTO allowed_vendors VALUES (?, '', ?)",
        [(name, datetime.now(UTC).isoformat()) for name in _STANDARD],
    )
    for vendor, address in contacts.items():
        connection.execute(
            "INSERT INTO allowed_vendors VALUES (?,?,?) ON CONFLICT(vendor_name) DO UPDATE "
            "SET support_email=excluded.support_email WHERE allowed_vendors.support_email=''",
            (vendor, address, datetime.now(UTC).isoformat()),
        )


class VendorStore:
    def __init__(self, connect):
        self.connect = connect

    def is_vendor_allowed(self, vendor: str) -> bool:
        with closing(self.connect()) as connection:
            return connection.execute("SELECT 1 FROM allowed_vendors WHERE vendor_name=?",
                                      (vendor.strip(),)).fetchone() is not None

    def vendor_support_email(self, vendor: str) -> str:
        with closing(self.connect()) as connection:
            row = connection.execute("SELECT support_email FROM allowed_vendors WHERE vendor_name=?",
                                     (vendor.strip(),)).fetchone()
        return row[0] if row else ""

    def add_allowed_vendor(self, vendor: str, support_email: str = "") -> None:
        from src.policy import PolicyEngine

        PolicyEngine().check_action("allow_vendor")
        vendor, support_email = vendor.strip(), support_email.strip()
        if not vendor or len(vendor) > 200 or any(ord(char) < 32 for char in vendor):
            raise ValueError("Enter a valid vendor name")
        if support_email and not re.fullmatch(r"[^\s<>,;@]+@[^\s<>,;@]+", support_email):
            raise ValueError("Enter a single valid support email")
        with closing(self.connect()) as connection, connection:
            connection.execute(
                "INSERT INTO allowed_vendors VALUES (?,?,?) ON CONFLICT(vendor_name) DO UPDATE "
                "SET support_email=excluded.support_email WHERE excluded.support_email<>''",
                (vendor, support_email, datetime.now(UTC).isoformat()),
            )
