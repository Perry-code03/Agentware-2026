"""Local control-center endpoints for preferences and approval decisions."""

import asyncio
import sqlite3
from contextlib import closing
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request

from src.approval_worker import ApprovalInterrupted, resolve_approval
from src.ledger import Ledger
from src.policy import PolicyViolation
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
    async def resolve(request: Request, identifier: int, decision: Literal["approve", "reject"],
                      source: Literal["live", "upload"] = "live") -> dict:
        check_origin(request)
        if request.app.state.closing.is_set():
            raise HTTPException(503, "The dashboard is shutting down")
        if runner.paused:
            raise HTTPException(409, "Resume BillGuard before reviewing an item")
        db = runner.upload_db if source == "upload" else runner.db
        if not db.is_file():
            raise HTTPException(404, "Approval item not found")
        try:
            return await resolve_approval(runner, db, identifier, decision == "approve", drafts)
        except ApprovalInterrupted:
            raise HTTPException(409, "Approval was interrupted. Check the audit trail and local drafts.") from None
        except LookupError:
            raise HTTPException(404, "Approval item not found") from None
        except ValueError:
            raise HTTPException(409, "Approval item already resolved") from None
        except PolicyViolation as error:
            raise HTTPException(409, error.decision.rule_triggered) from None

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
    pending = [{**item, "source": "live"} for item in pending]
    if runner.upload_db.exists():
        pending.extend({**item, "source": "upload"} for item in Ledger(runner.upload_db).preferences.pending())
    return {
        "rules": rules.model_dump(), "pending": pending, "savings": savings,
        "recent_bills": _recent_bills(runner.db, runner.upload_db),
        "paused": runner.paused,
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
