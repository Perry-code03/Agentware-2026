"""Confirmed operator resets, serialized against intake and approval workers."""

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Body, HTTPException, Request

from src import mock_gmail
from src.audit import Trace


def maintenance_routes(runner, check_origin) -> APIRouter:
    router = APIRouter()

    def check_idle(request):
        check_origin(request)
        if runner.actions or (runner.current and runner.current.active):
            raise HTTPException(409, "Finish or stop active work before clearing records")

    # Keep check and deletion in one control-loop turn so a worker cannot start between them.
    @router.post("/mock-gmail/clear")
    async def clear(request: Request, confirm: Literal["clear mock mailbox"] = Body(embed=True)):
        check_idle(request)
        trace = Trace(runner.traces)
        trace.append("HUMAN_CONFIRMED", "Clear mock inbox and drafts")
        mock_gmail.clear_sandbox()
        trace.append("COMPLETE", "Cleared mock mailbox")
        return mock_gmail.snapshot()

    @router.post("/ledger/reset")
    async def reset(request: Request, confirm: Literal["reset ledger"] = Body(embed=True)):
        check_idle(request)
        trace = Trace(runner.traces)
        trace.append("HUMAN_CONFIRMED", "Reset live and upload ledgers and clear mock mailbox")
        cleared = _reset_ledger(runner.db, runner.upload_db)
        mock_gmail.clear_sandbox()
        trace.append("COMPLETE", "Cleared billing records and mock mailbox", tables_cleared=cleared)
        return {"reset": True, "tables_cleared": cleared}

    return router


def _reset_ledger(*paths: Path) -> int:
    tables = (
        "bill_reports", "bill_followups", "bill_savings",
        "pending_approvals", "bills", "processed_messages", "staged_switches",
    )
    cleared = 0
    for path in paths:
        if not path.exists():
            continue
        with closing(sqlite3.connect(path)) as conn, conn:
            existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in tables:
                if table in existing:
                    conn.execute(f"DELETE FROM {table}")
                    cleared += 1
    return cleared
