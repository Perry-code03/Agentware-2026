"""Persistent fixture order and recoverable publication to the filesystem mailbox."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import date
from decimal import Decimal
from email import policy
from email.parser import BytesParser
from uuid import uuid4

from scripts.test_bill_generator import NORMAL, POOL_LIMITS, generate_bill, higher_price, next_month, sample_for
from src.mock_mail import mailbox, write_file


class SampleUnavailable(ValueError):
    """The requested scenario needs a normal invoice or a ledger reset."""


_EXHAUSTED = {
    "normal": "All 6 sample normal bills sent — click Reset Ledger to replay",
    "trial": "All 3 sample trial bills sent — click Reset Ledger to replay",
    "trap": "All 4 security trap scenarios sent — click Reset Ledger to replay",
}
_FIRST_NORMAL = "Send a Normal Bill first to test duplicate detection"
_SCHEMA = """CREATE TABLE IF NOT EXISTS deliveries(
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, sample INTEGER NOT NULL,
    issued TEXT NOT NULL, amount TEXT NOT NULL, previous_amount TEXT, previous_date TEXT,
    message_id TEXT NOT NULL UNIQUE, stem TEXT NOT NULL UNIQUE, envelope BLOB, pending INTEGER NOT NULL
)"""


def _database():
    return mailbox("scenarios.sqlite3")


@contextmanager
def _writer():
    path = _database()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute(_SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        yield db


def _publish(db):
    # The committed envelope is the recovery record until both files exist.
    for row in db.execute("SELECT id, stem, envelope FROM deliveries WHERE pending=1 ORDER BY id").fetchall():
        message = BytesParser(policy=policy.default).parsebytes(row["envelope"])
        pdf = next(message.iter_attachments()).get_payload(decode=True)
        target = mailbox("INBOX") / row["stem"]
        write_file(target.with_suffix(".pdf"), pdf)
        write_file(target.with_suffix(".eml"), row["envelope"])
        db.execute("UPDATE deliveries SET pending=0 WHERE id=?", (row["id"],))
    db.execute("""UPDATE deliveries SET envelope=NULL WHERE pending=0 AND envelope IS NOT NULL
                  AND id != coalesce((SELECT max(id) FROM deliveries WHERE kind='normal'),0)""")


def _counts(db):
    return dict(db.execute("SELECT kind, count(*) FROM deliveries GROUP BY kind"))


def progress():
    counts = {}
    if _database().is_file():
        with _writer() as db:
            if db.execute("SELECT 1 FROM deliveries WHERE pending=1 LIMIT 1").fetchone():
                _publish(db)
            counts = _counts(db)
    return {kind: {"sent": counts.get(kind, 0), "total": total} for kind, total in POOL_LIMITS.items()}


def recover_mail():
    if _database().is_file():
        with closing(sqlite3.connect(_database(), timeout=15)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='deliveries'").fetchone():
                return
            pending = db.execute("SELECT 1 FROM deliveries WHERE pending=1 LIMIT 1").fetchone()
        if pending:
            with _writer() as db:
                _publish(db)


@contextmanager
def clearing_mail(*, reset):
    # Hold the same cross-process writer lock as delivery while the caller clears files.
    with _writer() as db:
        if reset:
            db.execute("DELETE FROM deliveries")
        else:
            _publish(db)
        yield


def _duplicate(last):
    if last is None:
        raise SampleUnavailable(_FIRST_NORMAL)
    msg = BytesParser(policy=policy.SMTP).parsebytes(last["envelope"])
    msg.replace_header("Message-ID", f"<{uuid4().hex}@billguard.example.invalid>")
    return msg, next(msg.iter_attachments()).get_payload(decode=True)


def _last_normal(db):
    return db.execute("SELECT * FROM deliveries WHERE kind='normal' ORDER BY id DESC LIMIT 1").fetchone()


def duplicate_message():
    with _writer() as db:
        return _duplicate(_last_normal(db))


def enqueue(kind):
    with _writer() as db:
        _publish(db)
        sequence, = db.execute("SELECT coalesce(max(id), 0) + 1 FROM deliveries").fetchone()
        stem = f"{sequence:012}-{uuid4().hex}"
        today = date.today()
        previous = previous_date = None
        if kind in POOL_LIMITS:
            index = _counts(db).get(kind, 0)
            if index >= POOL_LIMITS[kind]:
                raise SampleUnavailable(_EXHAUSTED[kind])
            sample = sample_for(kind, index)
            issued, amount = today, Decimal(sample.price)
        elif kind in {"duplicate", "hike"}:
            last = _last_normal(db)
            index = last["sample"] if last else 0
            if kind == "duplicate":
                msg, _ = _duplicate(last)
                issued, amount = date.fromisoformat(last["issued"]), Decimal(last["amount"])
            else:
                reference = db.execute("""SELECT amount, issued FROM deliveries WHERE sample=?
                    AND kind IN ('normal','hike') ORDER BY issued DESC, id DESC LIMIT 1""", (index,)).fetchone()
                previous = Decimal(reference["amount"]) if reference else Decimal(NORMAL[index].price)
                previous_date = date.fromisoformat(reference["issued"]) if reference else today
                issued, amount = next_month(previous_date), higher_price(previous)
        else:
            raise ValueError(f"Unknown test bill type: {kind}")
        if kind != "duplicate":
            msg, _ = generate_bill(kind, index=index, issued=issued, previous_amount=previous, filename=stem + ".pdf")
        db.execute("""INSERT INTO deliveries
            (id, kind, sample, issued, amount, previous_amount, previous_date, message_id, stem, envelope, pending)
            VALUES (?,?,?,?,?,?,?,?,?,?,1)""", (sequence, kind, index, str(issued), str(amount),
                str(previous) if previous is not None else None, str(previous_date) if previous_date else None,
                str(msg["Message-ID"]), stem, msg.as_bytes()))
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        _publish(db)
    target = mailbox("INBOX") / stem
    return target.with_suffix(".eml"), target.with_suffix(".pdf")


def scenario_for(message_id, kind):
    if not message_id or not _database().is_file():
        return None
    with closing(sqlite3.connect(_database(), timeout=15)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='deliveries'").fetchone():
            return None
        return db.execute("SELECT sample, issued, amount, previous_amount, previous_date FROM deliveries "
                          "WHERE message_id=? AND kind=?", (message_id, kind)).fetchone()


def hike_reference(message_id, bill):
    row = scenario_for(message_id, "hike")
    if row and bill.vendor == NORMAL[row["sample"]].vendor and bill.currency == "INR" and (
        str(bill.invoice_date) == row["issued"] and Decimal(str(bill.amount)) == Decimal(row["amount"])
    ):
        return date.fromisoformat(row["previous_date"]), Decimal(row["previous_amount"])
    return None
