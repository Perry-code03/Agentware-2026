"""Automatically intake bills from a drop folder and the configured Gmail inbox."""

import asyncio
import logging
import time
from pathlib import Path
from uuid import uuid4

from src.audit import last_event, read_events
from src.google_auth import google_connected
from src.policy import PolicyEngine
from src.supervisor import Run, RunSupervisor
from src.mock_mail import has_unseen_mock
from src.watcher import imap_configured, mail_mode

_LOG = logging.getLogger(__name__)
_SUFFIXES = {".pdf", ".eml", ".txt", ".html", ".htm", ".csv", ".png", ".jpg", ".jpeg", ".webp"}


class BillDaemon:
    def __init__(self, runner: RunSupervisor, incoming: Path | None, *, interval: float = 20) -> None:
        self.runner = runner
        self.incoming = incoming
        self.interval = interval
        self.attempted: dict[Path, tuple[int, int]] = {}
        self.retries: dict[tuple[Path, tuple[int, int]], int] = {}

    async def watch(self, closing: asyncio.Event) -> None:
        while not closing.is_set():
            started = time.monotonic()
            try:
                await self.tick()
            except (OSError, ValueError) as error:
                _LOG.warning("Background intake could not run: %s", type(error).__name__)
            try:
                await asyncio.wait_for(closing.wait(), max(0, self.interval - (time.monotonic() - started)))
            except TimeoutError:
                continue

    def paused(self) -> bool:
        return self.runner.paused

    def next_file(self) -> tuple[Path, tuple[int, int]] | None:
        if self.incoming is None:
            return None
        self.incoming.mkdir(parents=True, exist_ok=True)
        candidates = []
        for path in self.incoming.iterdir():
            if path.suffix.lower() not in _SUFFIXES or path.is_symlink():
                continue
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            if path.is_file() and time.time() - stat.st_mtime >= 1:
                candidates.append((path, (stat.st_size, stat.st_mtime_ns)))
        self.attempted = {path: signature for path, signature in self.attempted.items() if path.exists()}
        self.retries = {key: value for key, value in self.retries.items() if key in candidates}
        return next(((path, signature) for path, signature in sorted(candidates)
                     if self.attempted.get(path) != signature), None)

    async def tick(self) -> None:
        if self.paused() or (self.runner.current and self.runner.current.active):
            return
        try:
            candidate = self.next_file()
        except OSError as error:
            _LOG.warning("Drop folder unavailable: %s", type(error).__name__)
            candidate = None
        if candidate:
            path, signature = candidate
            run = self.runner.start(path)
            status = await asyncio.shield(run.task)
            if status == 0 and _processed(run):
                if not self.paused():
                    self.archive(path, signature)
            elif status != 130:
                key = (path, signature)
                self.retries[key] = self.retries.get(key, 0) + 1
                if not last_event(run.trace.path).get("retryable") or self.retries[key] >= 3:
                    self.attempted[path] = signature
            return
        mode = getattr(self.runner, "mail_source", None) or mail_mode()
        if ((mode == "gmail" and imap_configured()) or (mode == "mock" and has_unseen_mock())
                or (mode == "real" and google_connected())):
            run = self.runner.start(background_poll=True, mail_source=mode)
            status = await asyncio.shield(run.task)
            if status not in (0, 130) and self.runner.visible is not run:
                failure = last_event(run.trace.path)
                _LOG.warning("Background IMAP poll failed (run %s): %s",
                             run.trace.run_id, failure.get("detail", "Worker did not finish"))

    def archive(self, path: Path, signature: tuple[int, int]) -> None:
        stat = path.stat()
        if (stat.st_size, stat.st_mtime_ns) != signature or path.is_symlink():
            return
        PolicyEngine().check_action("archive_processed_bill")
        processed = path.parent / "processed"
        processed.mkdir(exist_ok=True)
        if processed.is_symlink():
            raise OSError("The processed folder cannot be a symlink")
        target = processed / path.name
        if target.exists():
            target = processed / f"{path.stem}-{uuid4().hex[:8]}{path.suffix}"
        if not self.paused():
            path.rename(target)


def _processed(run: Run) -> bool:
    offset = 0
    while batch := read_events(run.trace.path, offset):
        offset = batch[-1][0]
        if any(event.get("bill") or event["state"] in {"DOCUMENT_REVIEW", "BILL_BLOCKED"}
               or event["detail"] == "Message already recorded" for _, event in batch):
            return True
    return False
