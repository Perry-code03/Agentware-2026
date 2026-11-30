"""Commands shared by the authorized Telegram chat and its report buttons."""

import asyncio

from src.ledger import read_burn
from src.telegram_approvals import handle_approval


async def handle_command(bot, command: str, text: str) -> None:
    runner = bot.runner
    if command == "/scan":
        if runner.paused:
            await bot._reply("BillGate is paused. Use /resume to continue.")
            return
        try:
            run = runner.scan_inbox()
        except RuntimeError as error:
            await bot._reply(str(error))
        else:
            await bot._reply(f"Inbox scan running. Run {run.trace.run_id}.")
    elif command == "/kill":
        stopped = await runner.stop_current(pause=True)
        result = f"Stopped run {stopped}." if stopped else "No run is active."
        await bot._reply(f"{result} Intake is paused. Use /resume to continue.")
    elif command == "/resume":
        if runner.kill_flag.exists():
            await bot._reply("Remove kill.flag on the host before resuming.")
        else:
            runner.automation_paused = False
            await bot._reply("BillGate intake resumed.")
    elif command == "/status":
        if runner.paused:
            state = "PAUSED"
        elif runner.current and runner.current.active:
            state = f"RUNNING · {runner.current.trace.run_id}"
        else:
            state = "READY"
        burn = await asyncio.to_thread(read_burn, runner.db)
        totals = [f"{code} {rate['monthly']:,.2f}/month | {rate['annual']:,.2f}/year"
                  for code, rate in burn.items()]
        await bot._reply("\n".join([state, *(totals or ["No recurring bills recorded yet."])]))
    elif command in {"/approvals", "/approve", "/reject"}:
        await handle_approval(bot, command, text)
    else:
        await bot._reply("Forward a bill, or use /scan, /status, /kill, /resume or /approvals.")
