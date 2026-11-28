"""Write and replay BillGuard's append-only JSONL audit trail."""

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4


class Trace:
    def __init__(self, directory: Path = Path("traces"), run_id: str | None = None) -> None:
        self.run_id = run_id or f"{datetime.now(UTC):%Y%m%d_%H%M%S}_{uuid4().hex[:8]}"
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / f"run_{self.run_id}.jsonl"

    def append(
        self, state: str, detail: str = "", *, policy_verdict: str | None = None,
        security_warnings: list[str] | None = None, tokens_used: int = 0,
        cost_usd: float = 0, **fields,
    ) -> dict:
        entry = {
            **fields,
            "utc_ts": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "run_id": self.run_id, "state": state, "detail": detail,
            "policy_verdict": policy_verdict, "security_warnings": security_warnings or [],
            "tokens_used": tokens_used, "cost_usd": cost_usd,
        }
        with self.path.open("a+b") as file:
            separator = b""
            if file.tell():
                file.seek(-1, 2)
                if file.read(1) != b"\n":
                    separator = b"\n"
            file.write(separator + (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
        return entry


def read_events(path: Path, offset: int = 0, limit: int = 200) -> list[tuple[int, dict]]:
    """Read complete records and return byte offsets for resumable streaming."""
    if not path.exists():
        return []
    events = []
    with path.open("rb") as file:
        file.seek(offset)
        for _ in range(limit):
            line = file.readline()
            if not line.endswith(b"\n"):
                break
            try:
                entry = json.loads(line)
            except ValueError:
                # A worker may have been terminated mid-write.
                continue
            events.append((file.tell(), entry))
    return events


def last_event(path: Path) -> dict:
    offset = 0
    last = {}
    while batch := read_events(path, offset):
        offset, last = batch[-1]
    return last


def replay(path: Path) -> None:
    offset = 0
    last = {}
    with path.open("rb"):
        pass
    while batch := read_events(path, offset):
        for offset, last in batch:
            badge = last.get("policy_verdict") or ""
            rule = last.get("rule_triggered") or ""
            print(f"{last['utc_ts']}  {last['state']}  {badge} {rule}  {last['detail']}".rstrip())
            for warning in last.get("security_warnings", []):
                print(f"  Security warning: {warning}")
    print(f"Total: {last.get('tokens_used', 0):,} tokens | estimated USD {last.get('cost_usd', 0):.6f}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("replay", help="Print a saved run timeline.")
    command.add_argument("trace_file", type=Path)
    args = parser.parse_args()
    try:
        replay(args.trace_file)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Cannot replay trace: {error}\n")


if __name__ == "__main__":
    main()
