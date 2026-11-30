"""BillGate command-line entry point."""

import argparse
import asyncio
from pathlib import Path

from dotenv import load_dotenv


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one BillGate watch cycle.")
    files = parser.add_mutually_exclusive_group()
    files.add_argument("--eml-file", type=Path)
    files.add_argument("--pdf-file", type=Path)
    files.add_argument("--bill-file", type=Path)
    parser.add_argument("--no-llm-fallback", action="store_true", help="Extract locally without Gemini.")
    parser.add_argument("--local-actions-only", action="store_true",
                        help="Keep reminders and draft actions local and suppress outbound notifications.")
    parser.add_argument("--db", type=Path, default=Path("billguard.db"))
    args = parser.parse_args()
    load_dotenv()

    async def run_cli() -> int:
        from src.supervisor import RunSupervisor

        run = RunSupervisor(db=args.db).start(
            args.eml_file or args.pdf_file or args.bill_file, offline_extraction=args.no_llm_fallback,
            local_actions_only=args.local_actions_only,
        )
        return await run.task

    try:
        status = asyncio.run(run_cli())
    except RuntimeError as error:
        parser.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        status = 130
    if status:
        raise SystemExit(status)


if __name__ == "__main__":
    main()
