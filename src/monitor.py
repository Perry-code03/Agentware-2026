"""Serve the local BillGuard dashboard and its live run feed."""

import asyncio
import json
import signal
import threading
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from src.audit import read_events
from src.ledger import read_burn
from src.supervisor import Run, RunSupervisor
from src.telegram_api import MAX_PDF_BYTES as _MAX_PDF_BYTES
from src.telegram_bot import start_telegram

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


def create_app(supervisor: RunSupervisor | None = None) -> FastAPI:
    runner = supervisor if supervisor is not None else RunSupervisor()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        load_dotenv()
        closing = asyncio.Event()
        app.state.closing = closing
        originals = _install_signal_handlers(closing)
        telegram = start_telegram(runner)
        stop_on_signal = asyncio.create_task(_stop_on_signal(closing, runner, telegram))
        try:
            yield
        finally:
            closing.set()
            await stop_on_signal
            for signum, handler in originals.items():
                signal.signal(signum, handler)

    app = FastAPI(title="BillGuard", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=_LOCAL_HOSTS)

    def start_run(**kwargs) -> dict:
        if app.state.closing.is_set():
            raise HTTPException(503, "The dashboard is shutting down")
        try:
            run = runner.start(**kwargs)
        except RuntimeError as error:
            raise HTTPException(409, str(error)) from None
        return {"run_id": run.trace.run_id}

    @app.get("/", response_class=HTMLResponse)
    async def dashboard() -> HTMLResponse:
        return HTMLResponse(_HTML.read_text(encoding="utf-8"))

    @app.get("/status")
    async def status() -> dict:
        current = runner.current
        burn = await asyncio.to_thread(read_burn, runner.db)
        return {
            "run_id": current.trace.run_id if current else None,
            "active": bool(current and current.active), "burn": burn,
        }

    @app.post("/run", status_code=202)
    async def gmail(request: Request) -> dict:
        _check_origin(request)
        return start_run()

    @app.post("/run/pdf", status_code=202)
    async def pdf(request: Request) -> dict:
        _check_origin(request)
        if runner.current and runner.current.active:
            raise HTTPException(409, "A watchdog run is already active")
        if request.headers.get("content-type", "").split(";")[0].lower() != "application/pdf":
            raise HTTPException(415, "Upload a PDF as application/pdf")
        temporary = TemporaryDirectory(prefix="billguard-pdf-")
        try:
            path = Path(temporary.name) / "uploaded.pdf"
            await _save_pdf(request, path)
            return start_run(path=path, temporary=temporary, local_actions_only=True)
        except BaseException:
            temporary.cleanup()
            raise

    @app.post("/kill")
    async def kill(request: Request) -> dict:
        _check_origin(request)
        stopped = await runner.stop_current()
        return {"stopped": True, "run_id": stopped} if stopped else {"stopped": False}

    @app.get("/events")
    async def events(request: Request, run_id: str | None = None) -> StreamingResponse:
        run = runner.current
        if run is None or (run_id is not None and run_id != run.trace.run_id):
            raise HTTPException(404, "Run not found")
        try:
            offset = max(0, int(request.headers.get("last-event-id", "0")))
        except ValueError:
            offset = 0
        return StreamingResponse(
            _stream(run, request, app.state.closing, offset),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


async def _save_pdf(request: Request, path: Path) -> None:
    size = 0
    with path.open("wb") as file:
        async for chunk in request.stream():
            size += len(chunk)
            if size > _MAX_PDF_BYTES:
                raise HTTPException(413, "PDF uploads are limited to 15 MiB")
            file.write(chunk)
    with path.open("rb") as file:
        if not file.read(8).startswith(b"%PDF-"):
            raise HTTPException(422, "The upload is not a PDF")


async def _stop_on_signal(
    closing: asyncio.Event, runner: RunSupervisor, telegram: asyncio.Task | None
) -> None:
    await closing.wait()
    if telegram is not None:
        telegram.cancel()
    try:
        await runner.stop_current()
    finally:
        if telegram is not None:
            with suppress(asyncio.CancelledError):
                await telegram


async def _stream(run: Run, request: Request, closing: asyncio.Event, offset: int):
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
            yield f"event: done\ndata: {json.dumps({'exit_code': run.task.result()})}\n\n"
            return
        await asyncio.sleep(0.10)


app = create_app()
