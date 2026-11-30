"""Write, hash-chain, verify, and replay BillGate's append-only JSONL audit trail."""

import argparse
import json
import os
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from src.egress import scrub_outbound_text

_GENESIS_HASH = "0" * 64


def import_error_detail(error: ImportError) -> str:
    message, _ = scrub_outbound_text(str(error))
    return f"{type(error).__name__}: {message}" if message else type(error).__name__


def _entry_digest(entry: dict) -> str:
    payload = {key: value for key, value in entry.items() if key != "entry_hash"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return sha256(canonical.encode("utf-8")).hexdigest()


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
        with self.path.with_suffix(".jsonl.lock").open("a+b") as lock, self.path.open("a+b") as file:
            _lock_append(lock)
            file.seek(0, 2)
            previous = last_event(self.path)
            prev_hash = previous.get("entry_hash", _GENESIS_HASH) if previous else _GENESIS_HASH
            entry = {
                **fields,
                "utc_ts": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "run_id": self.run_id, "state": state, "detail": detail,
                "policy_verdict": policy_verdict, "security_warnings": security_warnings or [],
                "tokens_used": tokens_used, "cost_usd": cost_usd,
                "prev_hash": prev_hash,
            }
            entry["entry_hash"] = _entry_digest(entry)
            separator = b""
            if file.tell():
                file.seek(-1, 2)
                if file.read(1) != b"\n":
                    separator = b"\n"
            file.write(separator + (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
        return entry


def _lock_append(file) -> None:
    if os.name == "nt":
        import msvcrt

        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_LOCK, 1)
    else:
        import fcntl

        fcntl.flock(file.fileno(), fcntl.LOCK_EX)


def read_events(path: Path, offset: int = 0, limit: int = 200) -> list[tuple[int, dict]]:
    """Read complete records and return byte offsets for resumable streaming."""
    try:
        file = path.open("rb")
    except FileNotFoundError:
        return []
    events = []
    with file:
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


def verify(path: Path) -> tuple[bool, int, str]:
    """Verify the SHA-256 hash chain across all complete records in a trace."""
    expected_prev = _GENESIS_HASH
    checked = 0
    with path.open("rb") as file:
        for number, line in enumerate(file, 1):
            try:
                if not line.endswith(b"\n"):
                    raise ValueError
                entry = json.loads(line)
            except ValueError:
                return False, checked, f"Record {number} is malformed or incomplete"
            if not isinstance(entry, dict) or "entry_hash" not in entry or "prev_hash" not in entry:
                return False, checked, f"Record {number} missing hash-chain fields"
            if entry["prev_hash"] != expected_prev:
                return False, checked, f"Record {number} prev_hash mismatch (possible tampering)"
            computed = _entry_digest(entry)
            if entry["entry_hash"] != computed:
                return False, checked, f"Record {number} entry_hash mismatch (modified record)"
            expected_prev = computed
            checked += 1
    if not checked:
        return False, 0, "Trace has no records"
    return True, checked, f"OK: {checked} record(s) verified with intact SHA-256 chain"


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
    replay_cmd = commands.add_parser("replay", help="Print a saved run timeline.")
    replay_cmd.add_argument("trace_file", type=Path)
    verify_cmd = commands.add_parser("verify", help="Verify tamper-evident SHA-256 hash chain.")
    verify_cmd.add_argument("trace_file", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "replay":
            replay(args.trace_file)
        else:
            ok, _, message = verify(args.trace_file)
            print(message)
            if not ok:
                raise SystemExit(1)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Cannot {args.command} trace: {error}\n")


if __name__ == "__main__":
    main()
