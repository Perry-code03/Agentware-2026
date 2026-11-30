"""Dashboard access to the bill ledger and active audit history."""

import csv
import json
import re
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, date, datetime
from io import StringIO
from pathlib import Path
from tempfile import mkdtemp

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from src.audit import verify
from src.policy import PolicyEngine

_COLUMNS = (
    "vendor", "plan_name", "amount", "currency", "billing_cycle",
    "renewal_date", "is_free_trial", "anomaly_flag", "created_at",
)
_TRACE_NAME = re.compile(r"run_[A-Za-z0-9_-]+\.jsonl")
_NO_CACHE = {"Cache-Control": "no-store"}


def _bill_rows(db: Path, query: str):
    if not db.is_file():
        return
    # StreamingResponse can advance the generator on different pool threads.
    with closing(sqlite3.connect(db, check_same_thread=False)) as connection:
        connection.row_factory = sqlite3.Row
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bills'").fetchone():
            yield from connection.execute(query)


def _csv_value(value):
    # Prevent spreadsheet formula evaluation of text supplied by a bill.
    if isinstance(value, str) and (value.startswith(("\t", "\r", "\n"))
                                  or value.lstrip().startswith(("=", "+", "-", "@"))):
        return "'" + value
    return value


def _ledger_csv(db: Path):
    buffer = StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(_COLUMNS)
    yield buffer.getvalue()
    for row in _bill_rows(db, f"SELECT {', '.join(_COLUMNS)} FROM bills ORDER BY id"):
        buffer.seek(0)
        buffer.truncate()
        writer.writerow(_csv_value(value) for value in row)
        yield buffer.getvalue()


def _renewals(*databases: Path) -> list[dict]:
    query = """
        SELECT * FROM bills WHERE message_id NOT LIKE 'seed:%'
    """
    def chronology(row):
        bill_date = row["bill_date"] if "bill_date" in row.keys() else row["renewal_date"] or row["created_at"][:10]
        return bill_date, row["created_at"], row["id"]

    rows = sorted((row for db in databases for row in _bill_rows(db, query)),
                  key=chronology, reverse=True)
    today = datetime.now(UTC).date()
    seen = set()
    upcoming = []
    for row in rows:
        key = tuple(str(row[field] or "").strip().casefold()
                    for field in ("vendor", "plan_name", "currency", "billing_cycle"))
        if key in seen:
            continue
        date_field = "trial_end_date" if row["is_free_trial"] and row["trial_end_date"] else "renewal_date"
        try:
            due = date.fromisoformat(row[date_field] or row["trial_end_date"] or "")
        except ValueError:
            continue
        seen.add(key)
        if due >= today:
            upcoming.append({field: row[field] for field in ("vendor", "plan_name", "currency", "amount")}
                            | {"due_date": due.isoformat(), "days_left": (due - today).days})
    return sorted(upcoming, key=lambda item: (item["due_date"], item["vendor"].casefold()))[:3]


def _trace_path(directory: Path, filename: str) -> Path | None:
    if not _TRACE_NAME.fullmatch(filename):
        return None
    candidate = directory / filename
    if candidate.is_symlink() or candidate.is_junction() or not candidate.is_file():
        return None
    return candidate if candidate.resolve().parent == directory else None


def _trace_files(directory: Path):
    for candidate in directory.glob("run_*.jsonl"):
        if path := _trace_path(directory, candidate.name):
            yield path


@contextmanager
def archive_traces(traces: Path):
    """Move active audit files into one reset batch. Restore them if clearing fails."""
    PolicyEngine().check_action("reset_records")
    if traces.is_symlink() or traces.is_junction():
        raise ValueError("Trace directory cannot be a link")
    directory = traces.resolve()
    paths = list(_trace_files(directory))
    with ExitStack() as rollback:
        if paths:
            archive = directory.parent / "backups" / "cleared_traces"
            if archive.resolve() != archive:
                raise ValueError("Trace archive cannot be a link")
            archive.mkdir(parents=True, exist_ok=True)
            batch = Path(mkdtemp(prefix=datetime.now(UTC).strftime("%Y%m%d_%H%M%S_"), dir=archive))
            rollback.callback(batch.rmdir)
            for path in paths:
                saved = path.rename(batch / path.name)
                rollback.callback(saved.rename, path)
        yield
        rollback.pop_all()


def history_routes(db: Path, upload_db: Path, traces: Path) -> APIRouter:
    router = APIRouter()

    @router.get("/export/csv")
    def export_csv() -> StreamingResponse:
        return StreamingResponse(_ledger_csv(db), media_type="text/csv", headers={
            **_NO_CACHE, "Content-Disposition": 'attachment; filename="billgate_ledger.csv"',
        })

    @router.get("/renewals")
    def renewals() -> list[dict]:
        return _renewals(db, upload_db)

    @router.get("/traces")
    def trace_list() -> list[dict]:
        directory = traces.resolve()
        entries = []
        for candidate in _trace_files(directory):
            try:
                modified = datetime.fromtimestamp(candidate.stat().st_mtime, UTC)
            except FileNotFoundError:
                continue
            entries.append({"filename": candidate.name, "modified_at": modified.isoformat()})
        return sorted(entries, key=lambda entry: (entry["modified_at"], entry["filename"]), reverse=True)

    @router.get("/traces/{filename}")
    def trace_detail(filename: str) -> dict:
        path = _trace_path(traces.resolve(), filename)
        if not path:
            raise HTTPException(404, "Trace not found")
        events = []
        try:
            with path.open("rb") as file:
                for line in file:
                    if not line.endswith(b"\n"):
                        break
                    try:
                        event = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(event, dict):
                        events.append(event)
        except FileNotFoundError:
            raise HTTPException(404, "Trace not found") from None
        return {"filename": filename, "events": events}

    @router.get("/traces/{filename}/verify")
    def verify_trace(filename: str) -> dict:
        path = _trace_path(traces.resolve(), filename)
        if not path:
            raise HTTPException(404, "Trace not found")
        try:
            verified, events, message = verify(path)
        except FileNotFoundError:
            raise HTTPException(404, "Trace not found") from None
        return {"verified": verified, "events": events, "message": message}

    return router
