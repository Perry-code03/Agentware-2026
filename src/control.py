"""Local control-center endpoints for preferences and approval decisions."""

import asyncio
import sqlite3
from contextlib import closing
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request

from src.ledger import Ledger
from src.preferences import BudgetRules
from src.supervisor import RunSupervisor


def control_routes(
    runner: RunSupervisor, check_origin: Callable, drafts: Path,
) -> APIRouter:
    router = APIRouter()

    @router.get("/controls")
    async def controls() -> dict:
        return await asyncio.to_thread(_snapshot, runner)

    @router.post("/rules")
    async def save_rules(request: Request, rules: BudgetRules) -> BudgetRules:
        check_origin(request)
        return await asyncio.to_thread(_save_rules, runner.db, rules)

    @router.post("/approvals/{identifier}/{decision}")
    async def resolve(request: Request, identifier: int, decision: Literal["approve", "reject"]) -> dict:
        check_origin(request)
        if runner.kill_flag.exists():
            raise HTTPException(409, "Remove kill.flag before approving or rejecting items")
        try:
            return await asyncio.to_thread(
                _resolve, runner.db, identifier, decision == "approve", drafts, runner.traces,
            )
        except LookupError:
            raise HTTPException(404, "Approval item not found") from None
        except ValueError:
            raise HTTPException(409, "Approval item already resolved") from None

    @router.post("/watcher/resume")
    async def resume(request: Request) -> dict:
        check_origin(request)
        if runner.kill_flag.exists():
            raise HTTPException(409, "Remove kill.flag to resume automatic intake")
        runner.automation_paused = False
        return {"paused": False}

    return router


def _snapshot(runner: RunSupervisor) -> dict:
    if runner.db.exists():
        preferences = Ledger(runner.db).preferences
        rules, pending, savings = preferences.rules(), preferences.pending(), preferences.savings()
    else:
        rules, pending, savings = BudgetRules(), [], {}
    return {
        "rules": rules.model_dump(), "pending": pending, "savings": savings,
        "recent_bills": _recent_bills(runner.db, runner.upload_db),
        "paused": runner.automation_paused or runner.kill_flag.exists(),
    }


def _recent_bills(*paths: Path) -> list[dict]:
    bills = []
    for path in paths:
        if not path.exists():
            continue
        with closing(sqlite3.connect(path)) as connection:
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='bills' AND type='table'").fetchone():
                continue
            rows = connection.execute(
                "SELECT message_id, vendor, plan_name, amount, currency, billing_cycle, "
                "anomaly_flag, created_at FROM bills WHERE message_id NOT LIKE 'seed:%' "
                "ORDER BY created_at DESC, id DESC LIMIT 30"
            )
            bills.extend(
                {"vendor": vendor, "plan": plan, "amount": amount, "currency": currency,
                 "cycle": cycle, "flags": flags.split(",") if flags else [],
                 "created_at": created, "message_id": message_id}
                for message_id, vendor, plan, amount, currency, cycle, flags, created in rows
            )
    recent = {}
    for bill in sorted(bills, key=lambda row: row["created_at"], reverse=True):
        recent.setdefault(bill.pop("message_id"), bill)
    return list(recent.values())[:30]


def _save_rules(db: Path, rules: BudgetRules) -> BudgetRules:
    return Ledger(db).preferences.save_rules(rules)


def _resolve(db: Path, identifier: int, approve: bool, drafts: Path, traces: Path) -> dict:
    return Ledger(db).preferences.resolve(identifier, approve, drafts, traces)
