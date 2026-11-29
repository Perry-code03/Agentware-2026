"""Command entry point for supervised workers."""

import asyncio
import json
import os
import sys
from pathlib import Path

from src.audit import Trace


def worker_main(payload: str) -> None:
    from src.config import load_dotenv

    from src.agent import BillGuard
    from src.ledger import Ledger
    from src.telegram_api import TelegramAPI, TelegramError, client

    args = json.loads(payload)
    for key in ("trace_dir", "reminder_dir", "kill_flag"):
        args[key] = Path(args[key])
    path = args.pop("path")
    db = args.pop("db")
    file_id = args.pop("telegram_file_id")
    load_dotenv()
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
        BillGuard(Ledger(db), **args).run(path)
    except Exception as error:
        print(f"BillGuard stopped: {type(error).__name__}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
