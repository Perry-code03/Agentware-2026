"""Command entry point for supervised workers."""

import asyncio
import json
import os
import sys
from pathlib import Path

from src.audit import Trace
from src.extraction import gemini_key


def worker_main(payload: str) -> None:
    from dotenv import load_dotenv

    from src.agent import BillGuard
    from src.ledger import Ledger
    from src.watcher import mail_mode
    from src.telegram_api import TelegramAPI, TelegramError, client

    args = json.loads(payload)
    for key in ("trace_dir", "reminder_dir", "kill_flag"):
        args[key] = Path(args[key])
    path = args.pop("path")
    db = args.pop("db")
    vendor_db = args.pop("vendor_db", None)
    file_id = args.pop("telegram_file_id")
    load_dotenv()
    if source := args.pop("mail_source", None):
        os.environ["MAIL_MODE"] = source
    try:
        if file_id:
            trace = Trace(args["trace_dir"], args["run_id"])
            trace.append("INGEST", "Download Telegram bill", policy_verdict="ALLOW")

            async def download() -> None:
                async with client() as session:
                    api = TelegramAPI(os.getenv("TELEGRAM_BOT_TOKEN", "").strip(), session)
                    await api.download_bill(file_id, Path(path))

            try:
                asyncio.run(download())
            except (TelegramError, OSError) as error:
                trace.append("FAILED", str(error) if isinstance(error, TelegramError) else "Could not save Telegram file")
                raise
        if path is None and mail_mode() == "mock":
            setting = os.getenv("MOCK_MAIL_USE_GEMINI", "").strip().lower()
            disabled = setting in {"0", "false", "no", "off"}
            use_gemini = not disabled and bool(gemini_key())
            args["notify_telegram"] = args["notify_webhook"]
            args.update(offline_pricing=True, notify_webhook=False)
            if not use_gemini:
                args["offline_extraction"] = True
            args["require_gemini"] = use_gemini
        BillGuard(Ledger(db, vendor_db=vendor_db), **args).run(path)
    except Exception as error:
        print(f"BillGate stopped: {type(error).__name__}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
