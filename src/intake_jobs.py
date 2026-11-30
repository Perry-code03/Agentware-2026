"""Persist bill follow-ups and reserve notifications before external delivery."""

from contextlib import closing

from src.schemas import BillRecord

SCHEMA = """
CREATE TABLE IF NOT EXISTS bill_followups (
    message_id TEXT PRIMARY KEY REFERENCES processed_messages(message_id),
    bill_json TEXT NOT NULL,
    flags TEXT NOT NULL,
    alert_attempted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS gmail_poll (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    page_token TEXT
);
INSERT OR IGNORE INTO gmail_poll (id) VALUES (1);
"""


class IntakeJobs:
    def __init__(self, connect):
        self.connect = connect

    def gmail_page(self) -> str | None:
        with closing(self.connect()) as connection:
            return connection.execute("SELECT page_token FROM gmail_poll WHERE id=1").fetchone()[0]

    def move_gmail_page(self, previous: str | None, following: str | None) -> None:
        if previous != following:
            with closing(self.connect()) as connection, connection:
                connection.execute("UPDATE gmail_poll SET page_token=? WHERE id=1 AND page_token IS ?",
                                   (following, previous))

    def pending(self, message_id: str) -> tuple[BillRecord, list[str]] | None:
        with closing(self.connect()) as connection:
            row = connection.execute("SELECT bill_json, flags FROM bill_followups WHERE message_id=?",
                                     (message_id,)).fetchone()
        return (BillRecord.model_validate_json(row[0]), row[1].split(",") if row[1] else []) if row else None

    def complete(self, message_id: str) -> None:
        with closing(self.connect()) as connection, connection:
            connection.execute("DELETE FROM bill_followups WHERE message_id=?", (message_id,))

    def claim_alert(self, message_id: str) -> bool:
        with closing(self.connect()) as connection, connection:
            changed = connection.execute(
                "UPDATE bill_followups SET alert_attempted=1 WHERE message_id=? AND alert_attempted=0",
                (message_id,),
            )
            return changed.rowcount > 0
