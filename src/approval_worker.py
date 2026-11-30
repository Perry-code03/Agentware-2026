"""Run approved draft effects in a process controlled by the stop switch."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from src.ledger import Ledger
from src.policy import PolicyViolation

_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv.pop(1)); "
    "from src.approval_worker import main; main()"
)


async def resolve_approval(
    runner, db: Path, identifier: int, approve: bool, drafts: Path, *, expected_run_id: str | None = None,
) -> dict:
    async def execute() -> dict:
        with TemporaryDirectory(prefix="billguard-approval-") as directory:
            reply = Path(directory) / "result.json"
            kwargs = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                      if os.name == "nt" else {"start_new_session": True})
            arguments = [str(db), identifier, approve, str(drafts), str(runner.traces), runner.mail_source,
                         str(runner.kill_flag), expected_run_id]
            process = subprocess.Popen(
                [sys.executable, "-c", _BOOTSTRAP, str(Path(__file__).resolve().parents[1]),
                 str(reply), json.dumps(arguments)], stdin=subprocess.DEVNULL, **kwargs,
            )
            try:
                while process.poll() is None:
                    if runner.paused:
                        await runner._terminate_tree(process)
                        raise ApprovalInterrupted
                    await asyncio.sleep(.025)
            except asyncio.CancelledError:
                await runner._terminate_tree(process)
                raise
            if process.returncode:
                raise RuntimeError("Approval worker failed")
            return json.loads(reply.read_text())

    if runner.paused:
        raise ApprovalInterrupted
    task = asyncio.create_task(execute())
    runner.track_action(task)
    try:
        outcome = await task
    except asyncio.CancelledError:
        if runner.paused:
            raise ApprovalInterrupted from None
        raise
    if outcome.get("error") == "missing":
        raise LookupError
    if outcome.get("error") == "resolved":
        raise ValueError
    if "rule" in outcome:
        raise PolicyViolation(outcome["rule"])
    return outcome


class ApprovalInterrupted(RuntimeError):
    pass


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv()
    filename, payload = sys.argv[1:]
    db, identifier, approve, drafts, traces, mail_source, *flags = json.loads(payload)
    if mail_source:
        os.environ["MAIL_MODE"] = mail_source
    try:
        result = Ledger(db).preferences.resolve(identifier, approve, Path(drafts), Path(traces),
                                                 kill_flag=Path(flags[0]) if flags else Path("kill.flag"),
                                                 expected_run_id=flags[1] if len(flags) > 1 else None)
    except LookupError:
        result = {"error": "missing"}
    except ValueError:
        result = {"error": "resolved"}
    except PolicyViolation as error:
        result = {"rule": error.decision.rule_triggered}
    Path(filename).write_text(json.dumps(result))
