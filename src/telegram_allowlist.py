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
    def __init__(self, api, chat_id, runner):
        self.api, self.chat_id, self.runner = api, chat_id, runner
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

    async def handle(self, query: dict, reply) -> None:
        message, sender, identifier = query.get("message") or {}, query.get("from") or {}, query.get("id")
        chat = message.get("chat") or {}
        if (not isinstance(identifier, str) or chat.get("type") != "private"
                or chat.get("id") != self.chat_id or sender.get("id") != self.chat_id):
            return
        data = query.get("data")
        if not isinstance(data, str) or not data.startswith(_PREFIX):
            return
        answer = {"callback_query_id": identifier}
        entry = self.pending.pop(data, None) if not self.runner.resetting else None
        if not entry or entry[2] <= monotonic():
            await self.api.call("answerCallbackQuery", data={**answer, "text": "This button has expired."})
            return
        run_id, vendor, _ = entry
        report = await asyncio.to_thread(latest_run_report, run_id, self.runner.db)
        if not report or report["bill"]["vendor"] != vendor or self.runner.resetting:
            await self.api.call("answerCallbackQuery", data={**answer, "text": "This bill is no longer available."})
            return
        try:
            await asyncio.to_thread(self._allow, vendor)
        except (OSError, SQLiteError, ValueError):
            await self.api.call("answerCallbackQuery", data={**answer, "text": "Unable to add this vendor."})
            return
        await self.api.call("answerCallbackQuery", data=answer)
        await reply(f"Added {vendor} to your trusted allowlist.")

    def _allow(self, vendor: str) -> None:
        allow_and_audit(Ledger(self.runner.db), self.runner.traces, vendor)
