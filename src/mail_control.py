"""Dashboard mail-source controls and their audit stream."""

import asyncio
import json
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from src.audit import Trace, read_events
from src.google_auth import google_connected
from src.mock_mail import has_unseen_mock, inject_test_email, list_mock_mail
from src.mock_scenarios import SampleUnavailable, progress
from src.reset_records import clear_mock_mailbox
from src.schemas import StrictRecord
from src.watcher import imap_configured, mail_mode

_GMAIL_UNAVAILABLE = (
    "Real Gmail is not configured. Add IMAP_USER and IMAP_APP_PASSWORD to .env (see README.md), "
    "or use Mock Gmail."
)


class MailSelection(StrictRecord):
    mode: Literal["mock", "gmail", "real"]


def mail_routes(runner, check_origin) -> APIRouter:
    router = APIRouter()

    def active_mode() -> str:
        return runner.mail_source or mail_mode()

    def change_mode(mode: str) -> None:
        previous = active_mode()
        runner.mail_source = mode
        if previous != mode:
            if runner.mail_trace is None:
                runner.mail_trace = Trace(runner.traces)
            runner.mail_trace.append("MAIL_MODE_CHANGED", f"Mail source switched to {'Real Gmail' if mode in {'real', 'gmail'} else 'Mock Gmail'}.",
                                     previous_mode=previous, mode=mode)

    @router.get("/mail-mode")
    async def get_mode() -> dict:
        return {"mode": active_mode(), "gmail_configured": imap_configured()}

    @router.post("/mail-mode")
    async def select_mode(request: Request, selection: MailSelection) -> dict:
        check_origin(request)
        if runner.resetting:
            raise HTTPException(409, "BillGate is clearing records")
        configured = imap_configured()
        if selection.mode == "real" and not google_connected():
            raise HTTPException(400, "Connect Gmail and Calendar using python -m src.setup first.")
        if selection.mode == "gmail" and not configured:
            change_mode("mock")
            raise HTTPException(400, _GMAIL_UNAVAILABLE)
        change_mode(selection.mode)
        return {"mode": selection.mode, "gmail_configured": configured}

    @router.get("/mail-mode/events")
    async def mode_events(request: Request) -> StreamingResponse:
        async def stream():
            trace = runner.mail_trace
            run_id, _, cursor = request.headers.get("last-event-id", "0").rpartition(":")
            try:
                offset = max(0, int(cursor)) if trace and run_id in ("", trace.run_id) else 0
            except ValueError:
                offset = 0
            while not request.app.state.closing.is_set() and not await request.is_disconnected():
                if trace is not runner.mail_trace:
                    trace, offset = runner.mail_trace, 0
                if trace and not runner.resetting:
                    for offset, entry in read_events(trace.path, offset):
                        yield f"id: {trace.run_id}:{offset}\ndata: {json.dumps(entry)}\n\n"
                await asyncio.sleep(.25)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @router.get("/mock-mail")
    def mock_mail() -> dict:
        return list_mock_mail()

    @router.post("/mock-mail/clear")
    async def clear_mock(request: Request) -> dict:
        check_origin(request)
        if (runner.resetting or (runner.current and runner.current.active)
                or any(not task.done() for task in runner.actions)):
            raise HTTPException(409, "Wait for the active run or approval to finish before clearing mail")
        runner.resetting = True
        try:
            await asyncio.to_thread(clear_mock_mailbox)
        except (OSError, ValueError):
            raise HTTPException(409, "Some mock mail files could not be cleared") from None
        finally:
            runner.resetting = False
        return {"inbox": [], "drafts": [], "progress": await asyncio.to_thread(progress)}

    @router.post("/mock-mail/send")
    async def mock_send(request: Request, kind: Literal["hike", "trial", "normal", "duplicate", "trap"]) -> dict:
        check_origin(request)
        if runner.resetting:
            raise HTTPException(409, "BillGate is clearing records")
        try:
            eml, pdf = await asyncio.to_thread(inject_test_email, kind)
        except SampleUnavailable as error:
            return {"status": "NOT_QUEUED", "message": str(error), "progress": await asyncio.to_thread(progress)}

        def start_mock(_finished=None):
            if request.app.state.closing.is_set() or runner.paused or active_mode() != "mock":
                return
            if runner.current and runner.current.active:
                runner.current.task.add_done_callback(start_mock)
            elif has_unseen_mock():
                return runner.start(mail_source="mock").trace.run_id

        run_id = start_mock()
        return {"eml": eml.name, "pdf": pdf.name, "status": "UNSEEN", "run_id": run_id}

    return router
