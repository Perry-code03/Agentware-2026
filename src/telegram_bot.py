"""Accept bills and watchdog commands from an authorized Telegram private chat."""

import asyncio
import logging
import os
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from src.audit import read_events
from src.firewall import scrub_outbound_text
from src.ledger import read_burn
from src.reports import mark_alert_sent
from src.supervisor import Run, RunSupervisor
from src.telegram_allowlist import TelegramAllowlist
from src.telegram_api import TelegramAPI, TelegramError, client
from src.upload import BILL_TYPES, MAX_BILL_BYTES

_LOG = logging.getLogger(__name__)


class TelegramBot:
    def __init__(self, api: TelegramAPI, chat_id: int, runner: RunSupervisor) -> None:
        self.api = api
        self.chat_id = chat_id
        self.runner = runner
        self.delivery: asyncio.Task | None = None
        self.allowlist = TelegramAllowlist(api, chat_id, runner)

    async def _reply(self, text: str, keyboard: dict | None = None) -> None:
        text, _ = scrub_outbound_text(text)
        while text:
            end = len(text) if len(text) <= 1900 else text.rfind("\n", 0, 1900)
            end = end if end > 0 else 1900
            data = {"chat_id": self.chat_id, "text": text[:end],
                    "link_preview_options": {"is_disabled": True}}
            if keyboard:
                data["reply_markup"] = keyboard
                keyboard = None
            await self.api.call("sendMessage", data=data)
            text = text[end:].lstrip("\n")

    async def poll(self) -> None:
        offset, delay = 0, 1
        try:
            while True:
                try:
                    updates = await self.api.call(
                        "getUpdates", data={"offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]},
                    )
                    if not isinstance(updates, list):
                        raise TelegramError("Invalid Telegram updates response")
                except TelegramError as error:
                    _LOG.warning("%s", error)
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30)
                    continue
                delay = 1
                for update in updates:
                    offset = max(offset, update["update_id"] + 1)
                    try:
                        if query := update.get("callback_query"):
                            await self.allowlist.handle(query, self._reply)
                        else:
                            await self.handle(update.get("message") or {})
                    except (TelegramError, OSError) as error:
                        _LOG.warning("Telegram update handling failed: %s", type(error).__name__)
        finally:
            if self.delivery is not None:
                self.delivery.cancel()
                with suppress(asyncio.CancelledError):
                    await self.delivery

    async def handle(self, message: dict) -> None:
        chat = message.get("chat", {})
        if chat.get("type") != "private" or chat.get("id") != self.chat_id:
            return
        text = (message.get("text") or "").strip()
        if text.startswith("/"):
            command = text.split(maxsplit=1)[0].partition("@")[0].lower()
            if command == "/kill":
                stopped = await self.runner.stop_current(pause=True)
                await self._reply(f"Stopped run {stopped}." if stopped else "No run is active.")
            elif command == "/resume":
                if self.runner.kill_flag.exists():
                    await self._reply("Remove kill.flag on the host before resuming.")
                else:
                    self.runner.automation_paused = False
                    await self._reply("BillGuard intake resumed.")
            elif command == "/status":
                burn = await asyncio.to_thread(read_burn, self.runner.db)
                totals = [f"{code} {rate['monthly']:,.2f}/month | {rate['annual']:,.2f}/year"
                          for code, rate in burn.items()]
                await self._reply("\n".join(totals) or "No recurring bills recorded yet.")
            else:
                await self._reply("Forward a bill file, send a photo, or paste bill text. Commands: /status and /kill.")
            return
        await self._queue_bill(text, message.get("document"), message.get("photo") or [])

    async def _queue_bill(self, text: str, document: dict | None, photos: list[dict]) -> None:
        if self.runner.paused:
            await self._reply("BillGuard is paused. Use /resume to continue.")
            return
        if self.delivery is not None and not self.delivery.done():
            await self._reply("A Telegram bill is already being processed. Please retry after its reply.")
            return
        if self.runner.current and self.runner.current.active:
            await self._reply("A watchdog run is active. Please retry when it finishes.")
            return

        file_id, suffix = None, ".txt"
        if photos:
            photo = next((photo for photo in reversed(photos)
                          if (photo.get("file_size") or 0) <= MAX_BILL_BYTES and photo.get("file_id")), None)
            if photo is None:
                await self._reply("Photos are limited to 15 MiB.")
                return
            file_id, suffix = photo["file_id"], ".jpg"
        elif document is not None:
            name = document.get("file_name") or ""
            file_id = document.get("file_id")
            suffix = Path(name).suffix.lower()
            if not suffix and document.get("mime_type") == "application/pdf":
                suffix = ".pdf"
            if not file_id or suffix not in BILL_TYPES:
                await self._reply("Send a PDF, EML, HTML, CSV, text file, image, or pasted bill text.")
                return
            if (document.get("file_size") or 0) > MAX_BILL_BYTES:
                await self._reply("Attachments are limited to 15 MiB.")
                return
        elif not text:
            await self._reply("Send a bill file or photo, or paste the bill as text.")
            return

        temporary = TemporaryDirectory(prefix="billguard-telegram-")
        try:
            path = Path(temporary.name) / f"telegram{suffix}"
            if not file_id:
                path.write_text(text, encoding="utf-8")
            run = self.runner.start(path, temporary=temporary, telegram_file_id=file_id,
                                    isolated_db=False, notify_webhook=False)
        except BaseException:
            temporary.cleanup()
            raise
        self.delivery = asyncio.create_task(self._deliver(run))
        self.runner.track_action(self.delivery)

    async def _deliver(self, run: Run) -> None:
        events: list[dict] = []
        try:
            status = await asyncio.shield(run.task)
            offset = 0
            while batch := read_events(run.trace.path, offset):
                offset = batch[-1][0]
                events.extend(event for _, event in batch)
            if self.runner.paused:
                return
            message, reminder = _result(events, status)
            notice, keyboard = await self.allowlist.for_run(run.trace.run_id) if status == 0 else ("", None)
            if notice:
                message += f"\n{notice}"
            await self._reply(message, keyboard)
            if status == 0 and any(event.get("bill") for event in events):
                await asyncio.to_thread(mark_alert_sent, self.runner.db, run.trace.run_id)
            if reminder:
                path = Path(reminder).resolve()
                if path.parent == self.runner.reminders.resolve() and path.suffix.lower() == ".ics":
                    with path.open("rb") as file:
                        await self.api.call("sendDocument", data={"chat_id": self.chat_id},
                                            files={"document": (path.name, file, "text/calendar")})
            _delivery_event(run, events, "Telegram reply delivered")
        except (TelegramError, OSError) as error:
            _LOG.warning("Telegram delivery failed: %s", type(error).__name__)
            _delivery_event(run, events, "Telegram reply delivery failed")


def _delivery_event(run: Run, events: list[dict], detail: str) -> None:
    latest = events[-1] if events else {}
    run.trace.append("TELEGRAM_DELIVERY", detail, policy_verdict="ALLOW",
                     tokens_used=latest.get("tokens_used", 0), cost_usd=latest.get("cost_usd", 0))


def _result(events: list[dict], status: int) -> tuple[str, str | None]:
    parts = []
    blocked = next((event for event in reversed(events) if event["state"] == "BILL_BLOCKED"), None)
    if status == 130:
        parts.append("BillGuard run stopped by the Kill Switch.")
    elif status:
        failure = next((event["detail"] for event in reversed(events) if event["state"] == "FAILED"), "")
        parts.append(f"BillGuard could not finish. {failure}".strip())
    elif blocked:
        parts.append(f"Bill blocked at {blocked['blocked_stage']}.")
    else:
        summary = next((event["detail"] for event in events if "pricing_sources" in event), None)
        skipped = next((event["detail"] for event in events if event["state"] == "VISION_SKIPPED"), None)
        review = next((event["detail"] for event in events if event["state"] == "DOCUMENT_REVIEW"), None)
        parts.append(summary or (f"Needs review. {review}" if review else None)
                     or skipped or "This bill is already recorded.")
        if summary and "\nAlerts:" not in summary:
            parts.append("No billing anomaly detected.")
        if summary and "https://" not in summary:
            parts.append("No cheaper plan found.")
    for event in events:
        warnings = event.get("security_warnings", [])
        parts.extend(f"REDACTED: {warning}" for warning in warnings)
        if event.get("policy_verdict") == "BLOCK":
            parts.append(f"BLOCK: {event.get('rule_triggered') or event['detail']}")
    reminder = next((event["reminder_path"] for event in events if "reminder_path" in event), None)
    return "\n".join(dict.fromkeys(parts)), reminder if status == 0 and not blocked else None


def start_telegram(runner: RunSupervisor) -> asyncio.Task | None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return None
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not chat.isascii() or not chat.isdecimal() or int(chat) <= 0:
        _LOG.warning("Telegram bot needs TELEGRAM_CHAT_ID for an authorized private chat")
        return None

    async def serve() -> None:
        async with client() as session:
            try:
                await TelegramBot(TelegramAPI(token, session), int(chat), runner).poll()
            except TelegramError as error:
                _LOG.warning("%s", error)

    return asyncio.create_task(serve())
