"""Run synchronous bill operations in a process the kill switch can stop."""

import asyncio
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from src.audit import Trace, last_event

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
        self.traces = traces
        self.reminders = reminders
        self.kill_flag = kill_flag
        self.current: Run | None = None

    def start(
        self, path: Path | None = None, *, offline_extraction: bool = False,
        local_actions_only: bool = False, temporary: TemporaryDirectory | None = None,
        isolated_db: bool = True, telegram_file_id: str | None = None, notify_webhook: bool = True,
    ) -> Run:
        if self.current is not None and self.current.active:
            raise RuntimeError("A watchdog run is already active")
        run = Run(Trace(self.traces))
        worker_args = {
            "path": str(path.resolve()) if path else None,
            "db": str((Path(temporary.name) / "test.db" if temporary and isolated_db else self.db).resolve()),
            "trace_dir": str(self.traces.resolve()), "reminder_dir": str(self.reminders.resolve()),
            "kill_flag": str(self.kill_flag.resolve()), "run_id": run.trace.run_id,
            "offline_extraction": offline_extraction, "local_actions_only": local_actions_only,
            "telegram_file_id": telegram_file_id, "notify_webhook": notify_webhook,
        }
        run.task = asyncio.create_task(self._run(run, worker_args, temporary))
        self.current = run
        return run

    async def stop_current(self) -> str | None:
        run = self.current
        if run is None or not run.active:
            return None
        await run.kill()
        return run.trace.run_id if run.task.result() == 130 else None

    async def _run(self, run: Run, arguments: dict, temporary: TemporaryDirectory | None) -> int:
        process = None
        try:
            if run.stop.is_set() or self.kill_flag.exists():
                self._log_kill(run)
                return 130
            separation = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                          if os.name == "nt" else {"start_new_session": True})
            process = subprocess.Popen(
                [sys.executable, "-c", _BOOTSTRAP, str(_PACKAGE_ROOT), json.dumps(arguments)],
                stdin=subprocess.DEVNULL, **separation,
            )
            while process.poll() is None:
                if run.stop.is_set() or self.kill_flag.exists():
                    await self._terminate(process)
                    self._log_kill(run)
                    return 130
                await asyncio.sleep(_POLL_INTERVAL)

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
            if process is not None:
                await self._terminate(process)
            self._log_kill(run)
            raise
        except OSError:
            run.trace.append("FAILED", "Could not start or stop the bill worker")
            return 1
        finally:
            if temporary is not None:
                temporary.cleanup()

    @staticmethod
    async def _terminate(process: subprocess.Popen) -> None:
        if process.poll() is None:
            process.kill()
        while process.poll() is None:
            await asyncio.sleep(_POLL_INTERVAL)

    @staticmethod
    def _log_kill(run: Run) -> None:
        last = last_event(run.trace.path)
        if last.get("state") != "KILLED":
            run.trace.append(
                "KILLED", "Run stopped by user", policy_verdict="KILLED", event="KILLED_BY_USER",
                tokens_used=last.get("tokens_used", 0), cost_usd=last.get("cost_usd", 0),
            )
            print("KILLED: Run stopped by user", flush=True)


def worker_main(payload: str) -> None:
    from dotenv import load_dotenv

    from src.agent import BillGuard
    from src.ledger import Ledger
    from src.telegram_api import TelegramAPI, TelegramError, client

    args = json.loads(payload)
    for key in ("trace_dir", "reminder_dir", "kill_flag"):
        args[key] = Path(args[key])
    path = args.pop("path")
    db = args.pop("db")
    file_id = args.pop("telegram_file_id")
    load_dotenv()
    try:
        if file_id:
            trace = Trace(args["trace_dir"], args["run_id"])
            trace.append("INGEST", "Download Telegram PDF", policy_verdict="ALLOW")

            async def download() -> None:
                async with client() as session:
                    api = TelegramAPI(os.getenv("TELEGRAM_BOT_TOKEN", "").strip(), session)
                    await api.download_pdf(file_id, Path(path))

            try:
                asyncio.run(download())
            except (TelegramError, OSError) as error:
                trace.append("FAILED", str(error) if isinstance(error, TelegramError) else "Could not save PDF")
                raise
        BillGuard(Ledger(db), **args).run(path)
    except Exception as error:
        print(f"BillGuard stopped: {type(error).__name__}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
