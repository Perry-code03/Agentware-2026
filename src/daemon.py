"""Automatically intake bills from a drop folder and the configured Gmail inbox."""

import asyncio
import logging
import re
import time
from pathlib import Path
from uuid import uuid4

from src.audit import last_event, read_events
from src.policy import PolicyEngine
from src.supervisor import Run, RunSupervisor
from src.watcher import imap_settings

_LOG = logging.getLogger(__name__)
_SUFFIXES = {".pdf", ".eml", ".txt", ".html", ".htm", ".csv", ".png", ".jpg", ".jpeg", ".webp"}


class BillDaemon:
    def __init__(self, runner: RunSupervisor, incoming: Path, *, interval: float = 20) -> None:
        self.runner = runner
        self.incoming = incoming
        self.interval = interval
        self.attempted: dict[Path, tuple[int, int]] = {}
        self.retries: dict[tuple[Path, tuple[int, int]], int] = {}

    async def watch(self, closing: asyncio.Event) -> None:
        self.incoming.mkdir(parents=True, exist_ok=True)
        while not closing.is_set():
            started = time.monotonic()
            try:
                await self.tick()
            except OSError:
                _LOG.warning("Could not read or archive an incoming bill")
            try:
                await asyncio.wait_for(closing.wait(), max(0, self.interval - (time.monotonic() - started)))
            except TimeoutError:
                continue

    def paused(self) -> bool:
        return self.runner.paused

    def next_file(self) -> tuple[Path, tuple[int, int]] | None:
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
        candidate = self.next_file()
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
        from src import mock_gmail
        if (mock_gmail.is_mock_mode() and mock_gmail.has_unseen()) or (not mock_gmail.is_mock_mode() and imap_configured()):
            run = self.runner.start(background_poll=True)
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
        processed = self.incoming / "processed"
        processed.mkdir(exist_ok=True)
        if processed.is_symlink():
            raise OSError("The processed folder cannot be a symlink")
        target = processed / path.name
        if target.exists():
            target = processed / f"{path.stem}-{uuid4().hex[:8]}{path.suffix}"
        if not self.paused():
            path.rename(target)


def imap_configured() -> bool:
    settings = imap_settings()
    host = settings["IMAP_HOST"]
    user = settings["IMAP_USER"].casefold()
    password = settings["IMAP_APP_PASSWORD"].casefold()
    if not (host and user and password):
        return False
    if user.startswith(("your_", "your-")) or user in {"example", "changeme", "replace_me"}:
        return False
    if password.startswith(("your_", "your-")) or password in {"changeme", "replace_me"}:
        return False
    return re.fullmatch(r"x{4,}", re.sub(r"[\s_-]", "", password)) is None


def _processed(run: Run) -> bool:
    offset = 0
    while batch := read_events(run.trace.path, offset):
        offset = batch[-1][0]
        if any(event.get("bill") or event["state"] in {"DOCUMENT_REVIEW"}
               or event["detail"] == "Message already recorded" for _, event in batch):
            return True
    return False
