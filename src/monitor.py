"""Serve the local BillGate dashboard and its live run feed."""

import asyncio
import json
import signal
import threading
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from src.audit import read_events
from src.control import control_routes
from src.daemon import BillDaemon
from src.google_auth import google_connected
from src.history_routes import history_routes
from src.ledger import read_burn
from src.mail_control import mail_routes
from src.reports import latest_run_report, recent_reports
from src.supervisor import Run, RunSupervisor
from src.upload import BILL_TYPES, MAX_BILL_BYTES as _MAX_PDF_BYTES, check_upload
from src.telegram_bot import start_telegram
from src.watcher import load_monitor_env

_HTML = Path(__file__).with_name("dashboard.html")
_LOCAL_HOSTS = ["localhost", "127.0.0.1", "[::1]"]


def _check_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "Only this dashboard can start or stop a run")


def _install_signal_handlers(closing: asyncio.Event) -> dict:
    if threading.current_thread() is not threading.main_thread():
        return {}
    loop = asyncio.get_running_loop()
    originals = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        previous = signal.getsignal(signum)
        if not callable(previous):
            continue
        originals[signum] = previous

        def shutdown(received, frame, handler=previous):
            loop.call_soon_threadsafe(closing.set)
            handler(received, frame)

        signal.signal(signum, shutdown)
    return originals


def create_app(
    supervisor: RunSupervisor | None = None, *, incoming: Path | None = None,
    drafts: Path = Path("drafts"),
) -> FastAPI:
    runner = supervisor if supervisor is not None else RunSupervisor()
    runner.approval_drafts = drafts

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        load_monitor_env(load_dotenv)
        closing = asyncio.Event()
        app.state.closing = closing
        originals = _install_signal_handlers(closing)
        telegram = start_telegram(runner)
        daemon = asyncio.create_task(BillDaemon(runner, incoming).watch(closing))
        stop_on_signal = asyncio.create_task(_stop_on_signal(closing, runner, telegram, daemon))
        try:
            yield
        finally:
            closing.set()
            await stop_on_signal
            for signum, handler in originals.items():
                signal.signal(signum, handler)

    app = FastAPI(title="BillGate", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=_LOCAL_HOSTS)
    app.include_router(control_routes(runner, _check_origin, drafts))

    app.include_router(mail_routes(runner, _check_origin))
    app.include_router(history_routes(runner.db, runner.upload_db, runner.traces))

    last_upload: Run | None = None

    def find_run(run_id):
        if run_id is None:
            return runner.visible
        return next((run for run in (runner.visible, runner.current, last_upload)
                     if run and run.trace.run_id == run_id), None)

    def start_run(start, *, upload=False, **kwargs) -> dict:
        nonlocal last_upload
        if app.state.closing.is_set():
            raise HTTPException(503, "The dashboard is shutting down")
        try:
            run = start(**kwargs)
        except RuntimeError as error:
            raise HTTPException(409, str(error)) from None
        if upload:
            last_upload = run
        return {"run_id": run.trace.run_id}

    @app.get("/", response_class=HTMLResponse)
    async def dashboard() -> HTMLResponse:
        return HTMLResponse(_HTML.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})

    @app.get("/reports")
    async def reports() -> list[dict]:
        return await asyncio.to_thread(recent_reports, runner.db, runner.upload_db)

    @app.get("/google/status")
    def google_status() -> dict:
        return {"connected": google_connected()}

    @app.get("/reminders/{filename}")
    async def reminder(filename: str) -> FileResponse:
        directory = runner.reminders.resolve()
        path = (directory / filename).resolve()
        if ("\\" in filename or path.parent != directory or not filename.lower().endswith(".ics")
                or not path.is_file()):
            raise HTTPException(404, "Reminder not found")
        return FileResponse(path, media_type="text/calendar", filename=filename)

    @app.get("/status")
    async def status() -> dict:
        current = runner.visible
        burn = await asyncio.to_thread(read_burn, runner.db)
        return {
            "run_id": current.trace.run_id if current else None,
            "active": bool(current and current.active), "burn": burn,
        }

    @app.get("/api/status")
    async def live_status(run_id: str | None = None) -> dict:
        run = find_run(run_id) if run_id else runner.current or runner.visible
        active = bool(run and run.active)
        outcome = await _run_outcome(run, runner.db, runner.upload_db) if run and not active else None
        if outcome and run is last_upload:
            outcome["direct_upload"] = True
        return {"status": "RUNNING" if active else "READY",
                "run_id": run.trace.run_id if run else run_id, "outcome": outcome}

    @app.post("/run", status_code=202)
    async def gmail(request: Request) -> dict:
        _check_origin(request)
        return start_run(runner.scan_inbox)

    @app.post("/run/pdf", status_code=202)
    async def pdf(request: Request) -> dict:
        if request.headers.get("content-type", "").split(";")[0].lower() != "application/pdf":
            raise HTTPException(415, "Upload a PDF as application/pdf")
        return await upload(request, "bill.pdf")

    @app.post("/run/upload", status_code=202)
    async def upload(request: Request, filename: str) -> dict:
        _check_origin(request)
        if runner.paused:
            raise HTTPException(409, "BillGate is paused. Resume intake before uploading.")
        if runner.current and runner.current.active:
            raise HTTPException(409, "A watchdog run is already active")
        suffix = Path(filename).suffix.lower()
        if suffix not in BILL_TYPES:
            raise HTTPException(415, "Upload a PDF, EML, TXT, HTML, CSV, JPEG, PNG, or WebP")
        temporary = TemporaryDirectory(prefix="billguard-upload-")
        try:
            path = Path(temporary.name) / f"uploaded{suffix}"
            await _save_upload(request, path)
            return start_run(runner.start, upload=True, path=path, temporary=temporary, local_actions_only=True)
        except BaseException:
            temporary.cleanup()
            raise

    @app.post("/kill")
    async def kill(request: Request) -> dict:
        _check_origin(request)
        stopped = await runner.stop_current(pause=True)
        return {"stopped": bool(stopped), "run_id": stopped, "paused": True}

    @app.get("/events")
    async def events(request: Request, run_id: str | None = None) -> StreamingResponse:
        run = find_run(run_id)
        if run is None:
            raise HTTPException(404, "Run not found")
        try:
            offset = max(0, int(request.headers.get("last-event-id", "0")))
        except ValueError:
            offset = 0
        return StreamingResponse(
            _stream(run, request, app.state.closing, offset, runner.db, runner.upload_db, direct_upload=run is last_upload),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


async def _save_upload(request: Request, path: Path) -> None:
    size = 0
    with path.open("wb") as file:
        async for chunk in request.stream():
            size += len(chunk)
            if size > _MAX_PDF_BYTES:
                raise HTTPException(413, "Bill uploads are limited to 15 MiB")
            file.write(chunk)
    try:
        check_upload(path)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None


async def _stop_on_signal(
    closing: asyncio.Event, runner: RunSupervisor, *services: asyncio.Task | None
) -> None:
    await closing.wait()
    tasks = [task for task in services if task is not None]
    for task in tasks:
        task.cancel()
    try:
        await runner.stop_current()
    finally:
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task


async def _stream(run: Run, request: Request, closing: asyncio.Event, offset: int, *databases: Path, direct_upload: bool = False):
    while not closing.is_set() and not await request.is_disconnected():
        batch = read_events(run.trace.path, offset)
        for offset, entry in batch:
            yield f"id: {offset}\ndata: {json.dumps(entry)}\n\n"
        if batch:
            continue
        if not run.active:
            # Read once more because the worker could have exited during the previous read.
            if read_events(run.trace.path, offset):
                continue
            outcome = await _run_outcome(run, *databases)
            if direct_upload:
                outcome["direct_upload"] = True
            yield f"event: run_end\ndata: {json.dumps(outcome)}\n\n"
            return
        await asyncio.sleep(0.10)


async def _run_outcome(run: Run, *databases: Path) -> dict:
    exit_code = 130 if run.task.cancelled() else (1 if run.task.exception() else run.task.result())
    run_id = run.trace.run_id
    report = await asyncio.to_thread(latest_run_report, run_id, *databases)
    status = "KILLED_BY_USER" if exit_code == 130 else "FAILED" if exit_code else (
        report["status"] if report else "COMPLETED"
    )
    return {"status": status, "run_id": run_id, "report": report, "exit_code": exit_code}


app = create_app(incoming=Path("incoming_bills"))
