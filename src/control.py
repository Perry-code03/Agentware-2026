"""Local control-center endpoints for preferences, approvals, Mock Gmail, Radar, and Trace Verify."""

import asyncio
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from src import audit, mock_gmail
from src.approval_worker import ApprovalInterrupted, resolve_approval
from src.currency_fx import normalized_monthly_burn
from src.ledger import Ledger, read_burn
from src.maintenance import maintenance_routes
from src.mock_portal import list_staged_switches
from src.policy import PolicyViolation
from src.preferences import BudgetRules
from src.renewal_radar import scan_upcoming_renewals
from src.schemas import BillRecord, RawEmail
from src.supervisor import RunSupervisor


class MockModeRequest(BaseModel):
    mode: Literal["mock", "real"]


def control_routes(
    runner: RunSupervisor, check_origin: Callable, drafts: Path,
) -> APIRouter:
    router = APIRouter()

    @router.get("/controls")
    async def controls() -> dict:
        return await asyncio.to_thread(_snapshot, runner)

    @router.get("/radar")
    async def radar() -> dict:
        return await asyncio.to_thread(scan_upcoming_renewals, runner.db)

    @router.get("/traces/{run_id}/verify")
    async def verify_trace(run_id: str) -> dict:
        if "/" in run_id or "\\" in run_id or ".." in run_id:
            raise HTTPException(400, "Invalid run_id")
        trace_path = runner.traces / f"run_{run_id}.jsonl"
        if not trace_path.is_file():
            raise HTTPException(404, "Trace file not found")
        ok, count, message = await asyncio.to_thread(audit.verify, trace_path)
        return {"run_id": run_id, "verified": ok, "events": count, "message": message}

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

    # --- Mock Gmail Sandbox Endpoints ---
    @router.get("/mock-gmail")
    async def get_mock_gmail() -> dict:
        return await asyncio.to_thread(mock_gmail.snapshot)

    @router.post("/mock-gmail/mode")
    async def set_mock_gmail_mode(request: Request, body: MockModeRequest) -> dict:
        check_origin(request)
        mode = await asyncio.to_thread(mock_gmail.set_mode, body.mode)
        return {"mode": mode, **await asyncio.to_thread(mock_gmail.snapshot)}

    @router.post("/mock-gmail/send/{kind}")
    async def send_mock_bill(
        request: Request, kind: Literal["hike", "trial", "normal", "duplicate", "trap"],
    ) -> dict:
        check_origin(request)
        if kind == "hike":
            await asyncio.to_thread(_seed_airnet_baseline, runner.db)
        queued = await asyncio.to_thread(mock_gmail.enqueue_mock_bill, kind)
        return {"queued": queued, "mock_gmail": await asyncio.to_thread(mock_gmail.snapshot)}

    router.include_router(maintenance_routes(runner, check_origin))
    return router


def _seed_airnet_baseline(db: Path) -> None:
    """Seed a prior-month INR 799 baseline so Send Hike Bill triggers PRICE_HIKE."""
    previous_month = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    bill = BillRecord(
        vendor="AirNet Fiber Broadband",
        plan_name="Home Fiber 100 Mbps",
        amount=799.0,
        currency="INR",
        billing_cycle="monthly",
    )
    email = RawEmail(
        message_id=f"seed:airnet-fiber-broadband:INR:{previous_month:%Y-%m}",
        sender="billing@airnet.example.invalid",
        subject="Demo prior-month baseline",
        body="",
    )
    Ledger(db).record_bill(email, bill, recorded_at=previous_month)


def _snapshot(runner: RunSupervisor) -> dict:
    if runner.db.exists():
        preferences = Ledger(runner.db).preferences
        rules, pending, savings = preferences.rules(), preferences.pending(), preferences.savings()
    else:
        rules, pending, savings = BudgetRules(), [], {}
    pending = [{**item, "source": "live"} for item in pending]
    if runner.upload_db.exists():
        pending.extend({**item, "source": "upload"} for item in Ledger(runner.upload_db).preferences.pending())
    burn = read_burn(runner.db)
    return {
        "rules": rules.model_dump(),
        "pending": pending,
        "savings": savings,
        "recent_bills": _recent_bills(runner.db, runner.upload_db),
        "paused": runner.paused,
        "mock_gmail": mock_gmail.snapshot(),
        "radar": scan_upcoming_renewals(runner.db),
        "staged_switches": sorted(list_staged_switches(runner.db) + list_staged_switches(runner.upload_db),
                                  key=lambda row: (row["created_at"], row["id"]), reverse=True)[:10],
        "normalized_burn": normalized_monthly_burn(burn),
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
