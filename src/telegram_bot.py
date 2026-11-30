"""Accept bills and watchdog commands from an authorized Telegram private chat."""

import asyncio
import logging
from contextlib import suppress
from pathlib import Path
from sqlite3 import Error as SQLiteError
from tempfile import TemporaryDirectory

from src.audit import read_events
from src.firewall import scrub_outbound_text
from src.reports import mark_alert_sent, reports_for_run
from src.supervisor import Run, RunSupervisor
from src.telegram_allowlist import TelegramAllowlist
from src.telegram_api import TelegramAPI, TelegramError, client, listener_settings, report_payloads
from src.telegram_approvals import handle_approval_callback
from src.telegram_commands import handle_command
from src.telegram_report import outcome_without_bill, render_report, report_keyboard
from src.upload import BILL_TYPES, MAX_BILL_BYTES

_LOG = logging.getLogger(__name__)


class TelegramBot:
    def __init__(self, api: TelegramAPI, chat_id: int | None, runner: RunSupervisor) -> None:
        self.api = api
        self.chat_id = chat_id
        self.runner = runner
        self.delivery: asyncio.Task | None = None
        self.allowlist = TelegramAllowlist(runner)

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
        try:
            async with asyncio.TaskGroup() as approvals:
                await self._poll_updates(approvals)
        finally:
            if self.delivery is not None:
                self.delivery.cancel()
                with suppress(asyncio.CancelledError):
                    await self.delivery

    async def _poll_updates(self, approvals: asyncio.TaskGroup) -> None:
        offset, delay = 0, 1
        while True:
            try:
                updates = await self.api.call("getUpdates", data={
                    "offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"],
                })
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
                        await self.handle_callback(query, approvals)
                    else:
                        await self.handle(update.get("message") or {}, approvals)
                except (TelegramError, OSError, SQLiteError) as error:
                    _LOG.warning("Telegram update handling failed: %s", type(error).__name__)

    def _authorized_chat(self, message: dict) -> bool:
        chat = message.get("chat") or {}
        return self.chat_id is not None and chat.get("type") == "private" and chat.get("id") == self.chat_id

    async def handle(self, message: dict, approvals: asyncio.TaskGroup | None = None) -> None:
        if not self._authorized_chat(message):
            return
        text = (message.get("text") or "").strip()
        if text.startswith("/"):
            command = text.split(maxsplit=1)[0].partition("@")[0].lower()
            if command in {"/approve", "/reject"}:
                await self._process_approval(approvals, handle_command, command, text)
            else:
                await handle_command(self, command, text)
            return
        await self._queue_bill(text, message.get("document"), message.get("photo") or [])

    async def handle_callback(self, query: dict, approvals: asyncio.TaskGroup | None = None) -> None:
        identifier = query.get("id")
        if not isinstance(identifier, str) or not identifier:
            return
        await self.api.call("answerCallbackQuery", data={"callback_query_id": identifier})
        message = query.get("message") or {}
        if not self._authorized_chat(message) or (query.get("from") or {}).get("id") != self.chat_id:
            return
        data = query.get("data")
        if isinstance(data, str) and data.startswith(("approve:", "dismiss:", "draft:")):
            await self._process_approval(approvals, handle_approval_callback, data, message)
        elif isinstance(data, str) and data.startswith("allow_vendor:"):
            await self.allowlist.handle(data, self._reply)
        elif data in ("action:scan", "action:status", "action:kill"):
            command = "/" + data.removeprefix("action:")
            await handle_command(self, command, command)
        else:
            await self._reply("This button is no longer available.")

    async def _process_approval(self, tasks, handler, *args) -> None:
        async def resolve():
            try:
                await handler(self, *args)
            except (TelegramError, OSError, SQLiteError) as error:
                _LOG.warning("Telegram approval reply failed: %s", type(error).__name__)

        if tasks is None:
            await resolve()
        else:
            tasks.create_task(resolve())

    async def _queue_bill(self, text: str, document: dict | None, photos: list[dict]) -> None:
        if self.runner.paused:
            await self._reply("BillGate is paused. Use /resume to continue.")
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
            if status == 130 or self.runner.paused:
                return
            reports = await asyncio.to_thread(reports_for_run, self.runner.db, run.trace.run_id)
            has_reports = bool(reports)
            if not reports:
                reports = [outcome_without_bill(run.trace, events, status)]
            notice, keyboard = await self.allowlist.for_run(run.trace.run_id) if status == 0 else ("", None)
            for report in reports:
                for data in report_payloads(self.chat_id, render_report(report, notice=notice),
                                            report_keyboard(report, keyboard)):
                    if self.runner.paused:
                        return
                    await self.api.call("sendMessage", data=data)
                reminder = report["actions_taken"]["reminder_filename"]
                if reminder:
                    await self._send_reminder(reminder)
            if status == 0 and has_reports:
                await asyncio.to_thread(mark_alert_sent, self.runner.db, run.trace.run_id)
            _delivery_event(run, events, "Telegram reply delivered")
        except (TelegramError, OSError, SQLiteError) as error:
            _LOG.warning("Telegram delivery failed: %s", type(error).__name__)
            _delivery_event(run, events, "Telegram reply delivery failed")

    async def _send_reminder(self, filename: str) -> None:
        path = (self.runner.reminders / filename).resolve()
        if path.parent == self.runner.reminders.resolve() and path.suffix.lower() == ".ics":
            with path.open("rb") as file:
                await self.api.call("sendDocument", data={"chat_id": self.chat_id},
                                    files={"document": (path.name, file, "text/calendar")})


def _delivery_event(run: Run, events: list[dict], detail: str) -> None:
    latest = events[-1] if events else {}
    run.trace.append("TELEGRAM_DELIVERY", detail, policy_verdict="ALLOW",
                     tokens_used=latest.get("tokens_used", 0), cost_usd=latest.get("cost_usd", 0))


def start_telegram(runner: RunSupervisor) -> asyncio.Task | None:
    if not (settings := listener_settings()):
        return None
    token, chat = settings

    async def serve() -> None:
        async with client() as session:
            try:
                await TelegramBot(TelegramAPI(token, session), chat, runner).poll()
            except TelegramError as error:
                _LOG.warning("%s", error)

    return asyncio.create_task(serve())
