"""Expose the existing approval queue to the authorized private Telegram chat."""

import asyncio
import re
from pathlib import Path
from sqlite3 import Error as SQLiteError

from src.approval_worker import ApprovalInterrupted, resolve_approval
from src.ledger import Ledger
from src.policy import PolicyViolation
from src.reports import reports_for_run
from src.telegram_api import GMAIL_DRAFTS_BUTTON, TelegramError, report_markup

_UNAVAILABLE = "Approval unavailable. Check that intake is running and the item is still pending."
_APPROVAL_ERRORS = (LookupError, ValueError, ApprovalInterrupted, PolicyViolation, RuntimeError, SQLiteError, OSError)


async def _resolve(bot, identifier: int, approve: bool, run_id: str | None) -> dict:
    return await resolve_approval(bot.runner, bot.runner.db, identifier, approve,
                                  getattr(bot.runner, "approval_drafts", Path("drafts")), expected_run_id=run_id)


async def handle_approval_callback(bot, data: str, message: dict) -> None:
    try:
        result = await _resolve_callback(bot, data, message.get("text") or "")
    except _APPROVAL_ERRORS:
        await bot._reply(_UNAVAILABLE)
        return
    note = "❌ Approval dismissed."
    if result["status"] == "APPROVED":
        if result["gmail_draft_appended"]:
            note = "✅ Gmail draft created. It has not been sent."
        elif result["draft"]:
            note = "✅ Draft saved for review. Gmail Drafts was unavailable."
        else:
            note = "✅ Review approved."
    await _edit_report(bot, message, note, result["gmail_draft_appended"])


async def _resolve_callback(bot, data: str, text: str) -> dict:
    if legacy := re.fullmatch(r"draft:(approve|reject):([0-9]{1,19}):([\w-]{1,32})", data, re.ASCII):
        action, identifier, run_id = legacy.groups()
        return await _resolve(bot, int(identifier), action == "approve", run_id)
    callback = re.fullmatch(r"(approve|dismiss):([0-9]{1,19})", data)
    trace = re.fullmatch(r"• Trace: run_([\w-]{1,32})\.jsonl", text.rstrip().split("\n")[-1], re.ASCII)
    if not callback or not trace:
        raise LookupError("Approval callback could not be linked to a run")
    action, raw_id = callback.groups()
    identifier = int(raw_id)
    reports = await asyncio.to_thread(reports_for_run, bot.runner.db, trace[1])
    approval = next((report for report in reports if report["approval_id"] == identifier), None)
    if not approval:
        raise LookupError("Approval is no longer available")
    return await _resolve(bot, identifier, action == "approve", approval["approval_run_id"])


async def _edit_report(bot, message: dict, note: str, gmail_draft_created: bool) -> None:
    rows = (message.get("reply_markup") or {}).get("inline_keyboard", [])
    kept = [[button for button in row
             if not button.get("callback_data", "").startswith(("approve:", "dismiss:", "draft:", "action:"))] for row in rows]
    kept = [row for row in kept if row]
    if gmail_draft_created and not any(GMAIL_DRAFTS_BUTTON in row for row in kept):
        kept.append([GMAIL_DRAFTS_BUTTON])
    markup = report_markup(kept)
    if isinstance(message.get("message_id"), int):
        original = message.get("text") or ""
        text = f"{original}\n\n{note}" if original else note
        try:
            await bot.api.call("editMessageText", data={
                "chat_id": bot.chat_id, "message_id": message["message_id"], "text": text,
                "entities": message.get("entities") or [], "reply_markup": markup,
                "link_preview_options": {"is_disabled": True},
            })
            return
        except TelegramError:
            pass
    await bot._reply(note, markup)


async def handle_approval(bot, command: str, text: str, *, run_id: str | None = None) -> None:
    if command == "/approvals":
        def pending():
            return Ledger(bot.runner.db).preferences.pending()[:10]

        items = await asyncio.to_thread(pending)
        listing = "\n".join(f'{item["id"]}: {item["vendor"]} · {item["action_type"]}' for item in items)
        await bot._reply(f"{listing}\nUse /approve ID or /reject ID." if listing else "No pending approvals.")
        return

    parts = text.split()
    if len(parts) != 2 or not parts[1].isascii() or not parts[1].isdecimal() or len(parts[1]) > 18:
        await bot._reply(f"Use {command} ID from /approvals.")
        return
    try:
        result = await _resolve(bot, int(parts[1]), command == "/approve", run_id)
    except _APPROVAL_ERRORS:
        await bot._reply(_UNAVAILABLE)
        return
    note = " Draft saved for review." if result.get("draft") else ""
    await bot._reply(f'Approval {parts[1]}: {result["status"].lower()}.{note}')
