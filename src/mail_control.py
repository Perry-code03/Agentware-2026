"""Dashboard mail-source controls and their audit stream."""

import asyncio
import json
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from src.audit import Trace, read_events
from src.mock_mail import has_unseen_mock, inject_test_email, list_mock_mail
from src.schemas import StrictRecord
from src.watcher import imap_configured, mail_mode

_GMAIL_UNAVAILABLE = (
    "Real Gmail is not configured. Add IMAP_USER and IMAP_APP_PASSWORD to .env (see README.md), "
    "or use Mock Gmail."
)


class MailSelection(StrictRecord):
    mode: Literal["mock", "gmail"]


def mail_routes(runner, check_origin) -> APIRouter:
    router = APIRouter()
    trace = None

    def active_mode() -> str:
        return runner.mail_source or mail_mode()

    def change_mode(mode: str) -> None:
        nonlocal trace
        previous = active_mode()
        runner.mail_source = mode
        if previous != mode:
            if trace is None:
                trace = Trace(runner.traces)
            trace.append("MAIL_MODE_CHANGED", f"Mail source switched to {'Real Gmail' if mode == 'gmail' else 'Mock Gmail'}.",
                         previous_mode=previous, mode=mode)

    @router.get("/mail-mode")
    async def get_mode() -> dict:
        return {"mode": active_mode(), "gmail_configured": imap_configured()}

    @router.post("/mail-mode")
    async def select_mode(request: Request, selection: MailSelection) -> dict:
        check_origin(request)
        configured = imap_configured()
        if selection.mode == "gmail" and not configured:
            change_mode("mock")
            raise HTTPException(400, _GMAIL_UNAVAILABLE)
        change_mode(selection.mode)
        return {"mode": selection.mode, "gmail_configured": configured}

    @router.get("/mail-mode/events")
    async def mode_events(request: Request) -> StreamingResponse:
        async def stream():
            try:
                offset = max(0, int(request.headers.get("last-event-id", "0")))
            except ValueError:
                offset = 0
            while not request.app.state.closing.is_set() and not await request.is_disconnected():
                for offset, entry in read_events(trace.path, offset) if trace else ():
                    yield f"id: {offset}\ndata: {json.dumps(entry)}\n\n"
                await asyncio.sleep(.25)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @router.get("/mock-mail")
    def mock_mail() -> dict:
        return list_mock_mail()

    @router.post("/mock-mail/send")
    async def mock_send(request: Request, kind: Literal["hike", "trial", "normal", "duplicate", "trap"]) -> dict:
        check_origin(request)
        if runner.resetting:
            raise HTTPException(409, "BillGuard is clearing records")
        eml, pdf = await asyncio.to_thread(inject_test_email, kind)

        def start_mock(_finished=None):
            if request.app.state.closing.is_set() or runner.paused or active_mode() != "mock":
                return
            if runner.current and runner.current.active:
                runner.current.task.add_done_callback(start_mock)
            elif has_unseen_mock():
                return runner.start(notify_webhook=False, mail_source="mock").trace.run_id

        run_id = start_mock()
        return {"eml": eml.name, "pdf": pdf.name, "status": "UNSEEN", "run_id": run_id}

    return router
