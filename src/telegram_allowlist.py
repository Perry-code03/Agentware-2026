"""Bind allowlist callbacks to a recent bill in the authorized Telegram chat."""

import asyncio
from secrets import token_urlsafe
from sqlite3 import Error as SQLiteError
from time import monotonic

from src.ledger import Ledger
from src.reports import latest_run_report
from src.vendor_store import allow_and_audit

_PREFIX = "allow_vendor:"
_EXPIRY_SECONDS = 3600
_LIMIT = 128


class TelegramAllowlist:
    def __init__(self, runner):
        self.runner = runner
        self.pending: dict[str, tuple[str, str, float]] = {}

    async def for_run(self, run_id: str) -> tuple[str, dict | None]:
        report = await asyncio.to_thread(latest_run_report, run_id, self.runner.db)
        if not report or not report["is_unknown_vendor"] or report["status"] != "COMPLETED":
            return "", None
        vendor = report["bill"]["vendor"]
        now = monotonic()
        self.pending = {key: entry for key, entry in self.pending.items() if entry[2] > now}
        if len(self.pending) >= _LIMIT:
            self.pending.pop(next(iter(self.pending)))
        data = _PREFIX + token_urlsafe(16)
        self.pending[data] = (run_id, vendor, now + _EXPIRY_SECONDS)
        return f"{vendor} is unknown and is not on your allowlist.", {"inline_keyboard": [[
            {"text": "Add to Allowlist", "callback_data": data},
        ]]}

    async def handle(self, data: str, reply) -> None:
        entry = self.pending.pop(data, None) if not self.runner.resetting else None
        if not entry or entry[2] <= monotonic():
            await reply("This button has expired.")
            return
        run_id, vendor, _ = entry
        report = await asyncio.to_thread(latest_run_report, run_id, self.runner.db)
        if not report or report["bill"]["vendor"] != vendor or self.runner.resetting:
            await reply("This bill is no longer available.")
            return
        try:
            await asyncio.to_thread(self._allow, vendor)
        except (OSError, SQLiteError, ValueError):
            await reply("Unable to add this vendor.")
            return
        await reply(f"Added {vendor} to your trusted allowlist.")

    def _allow(self, vendor: str) -> None:
        allow_and_audit(Ledger(self.runner.db), self.runner.traces, vendor)
