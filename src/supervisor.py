"""Run synchronous bill operations in an isolated process group the kill switch can hard-stop."""

import asyncio
import json
import os
import signal
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from src.audit import Trace, last_event, read_events
from src.stop import pause_path, stopped
from src.watcher import mail_mode
from src.worker import worker_main as worker_main

_POLL_INTERVAL = 0.025
_PACKAGE_ROOT = Path(__file__).resolve().parents[1]
_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv.pop(1)); "
    "from src.supervisor import worker_main; worker_main(sys.argv[1])"
)


@dataclass
class Run:
    trace: Trace
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[int] | None = None
    poll_source: str | None = None

    @property
    def active(self) -> bool:
        return self.task is not None and not self.task.done()

    async def kill(self) -> None:
        self.stop.set()
        if self.task is not None:
            await asyncio.shield(self.task)


class RunSupervisor:
    def __init__(
        self, *, db: Path = Path("billguard.db"), traces: Path = Path("traces"),
        reminders: Path = Path("reminders"), kill_flag: Path = Path("kill.flag"),
    ) -> None:
        self.db = db
        self.upload_db = db.with_name(f"{db.stem}-uploads.db")
        self.traces = traces
        self.reminders = reminders
        self.kill_flag = kill_flag
        self.mail_source: str | None = None
        self.mail_trace: Trace | None = None
        self.resetting = False
        self.current: Run | None = None
        self.visible: Run | None = None
        self.actions: set[asyncio.Task] = set()

    @property
    def automation_paused(self) -> bool:
        return pause_path(self.kill_flag).exists()

    @automation_paused.setter
    def automation_paused(self, value: bool) -> None:
        if value:
            pause_path(self.kill_flag).touch()
        else:
            pause_path(self.kill_flag).unlink(missing_ok=True)

    @property
    def paused(self) -> bool:
        return self.resetting or stopped(self.kill_flag)

    def scan_inbox(self) -> Run:
        current = self.current
        if (current and current.active and current is not self.visible and not self.paused
                and current.poll_source == (self.mail_source or mail_mode())):
            self.visible = current
            return current
        return self.start()

    def start(
        self, path: Path | None = None, *, offline_extraction: bool = False,
        local_actions_only: bool = False, temporary: TemporaryDirectory | None = None,
        isolated_db: bool = True, telegram_file_id: str | None = None, notify_webhook: bool = True,
        background_poll: bool = False, mail_source: str | None = None,
    ) -> Run:
        if self.paused:
            raise RuntimeError("BillGate is paused. Resume intake before starting a run.")
        if self.current is not None and self.current.active:
            raise RuntimeError("A watchdog run is already active")
        source = mail_source or self.mail_source
        if background_poll and source is None:
            source = mail_mode()
        run = Run(Trace(self.traces), poll_source=source if background_poll else None)
        worker_args = {
            "path": str(path.resolve()) if path else None,
            "mail_source": source,
            "vendor_db": str(self.db.resolve()) if temporary and isolated_db and self.db.is_file() else None,
            "db": str((self.upload_db if temporary and isolated_db else self.db).resolve()),
            "trace_dir": str(self.traces.resolve()), "reminder_dir": str(self.reminders.resolve()),
            "kill_flag": str(self.kill_flag.resolve()), "run_id": run.trace.run_id,
            "offline_extraction": offline_extraction, "local_actions_only": local_actions_only,
            "telegram_file_id": telegram_file_id, "notify_webhook": notify_webhook,
        }
        run.task = asyncio.create_task(self._run(run, worker_args, temporary, background_poll))
        self.current = run
        if not background_poll:
            self.visible = run
        return run

    async def stop_current(self, *, pause: bool = False) -> str | None:
        if pause:
            self.automation_paused = True
        run = self.current
        was_active = bool(run and run.active)
        actions = tuple(self.actions)
        for action in actions:
            action.cancel()
        if was_active:
            await run.kill()
        if actions:
            await asyncio.gather(*actions, return_exceptions=True)
        return run.trace.run_id if was_active and run.task.result() == 130 else None

    def track_action(self, task: asyncio.Task) -> None:
        self.actions.add(task)
        task.add_done_callback(self.actions.discard)

    async def _run(
        self, run: Run, arguments: dict, temporary: TemporaryDirectory | None, background_poll: bool,
    ) -> int:
        process = None
        offset = 0
        try:
            if run.stop.is_set() or self.paused:
                self._log_kill(run, stopped_in_ms=0)
                return 130
            separation = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                          if os.name == "nt" else {"start_new_session": True})
            process = subprocess.Popen(
                [sys.executable, "-c", _BOOTSTRAP, str(_PACKAGE_ROOT), json.dumps(arguments)],
                stdin=subprocess.DEVNULL, **separation,
            )
            while process.poll() is None:
                if run.stop.is_set() or self.paused:
                    t0 = monotonic()
                    await self._terminate_tree(process)
                    elapsed_ms = round((monotonic() - t0) * 1000, 1)
                    self._log_kill(run, stopped_in_ms=elapsed_ms, db=Path(arguments["db"]))
                    return 130
                if background_poll and self.visible is not run:
                    offset = self._publish_if_found(run, offset)
                await asyncio.sleep(_POLL_INTERVAL)

            if background_poll and self.visible is not run:
                self._publish_if_found(run, offset)
            status = process.returncode
            last = last_event(run.trace.path)
            if last.get("state") == "KILLED":
                return 130
            if status and last.get("state") != "FAILED":
                run.trace.append("FAILED", "Bill worker stopped unexpectedly",
                                 tokens_used=last.get("tokens_used", 0),
                                 cost_usd=last.get("cost_usd", 0))
            return status
        except asyncio.CancelledError:
            t0 = monotonic()
            if process is not None:
                await self._terminate_tree(process)
            elapsed_ms = round((monotonic() - t0) * 1000, 1)
            self._log_kill(run, stopped_in_ms=elapsed_ms, db=Path(arguments["db"]))
            raise
        except OSError:
            run.trace.append("FAILED", "Could not start or stop the bill worker")
            return 1
        finally:
            if temporary is not None:
                temporary.cleanup()

    def _publish_if_found(self, run: Run, offset: int) -> int:
        while batch := read_events(run.trace.path, offset):
            offset = batch[-1][0]
            if any(event.get("bill") or event["state"] in {"BILL_BLOCKED", "BILL_FAILED"} for _, event in batch):
                self.visible = run
                break
        return offset

    @staticmethod
    async def _terminate_tree(process: subprocess.Popen) -> None:
        """Hard-terminate the entire worker process group so no child tool survives."""
        if process.poll() is None:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                )
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if process.poll() is None:
                process.kill()
        while process.poll() is None:
            await asyncio.sleep(_POLL_INTERVAL)

    @staticmethod
    def _log_kill(run: Run, *, stopped_in_ms: float | None = None, db: Path | None = None) -> None:
        last = last_event(run.trace.path)
        if last.get("state") != "KILLED":
            interrupted = last.get("state", "PRE_START")
            detail = (
                f"Run stopped by user during {interrupted} in {stopped_in_ms} ms"
                if stopped_in_ms is not None
                else f"Run stopped by user during {interrupted}"
            )
            run.trace.append(
                "KILLED",
                detail,
                policy_verdict="KILLED",
                event="KILLED_BY_USER",
                interrupted_state=interrupted,
                stopped_in_ms=stopped_in_ms,
                pending_actions_cancelled=True,
                tokens_used=last.get("tokens_used", 0),
                cost_usd=last.get("cost_usd", 0),
            )
            if db and db.is_file():
                from src.bill_outcome import persist_interrupted_bill

                persist_interrupted_bill(db, run.trace, interrupted)
            print(f"KILLED: {detail}", flush=True)
