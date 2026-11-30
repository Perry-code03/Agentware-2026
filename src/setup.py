"""Configure BillGate from an interactive terminal or with judge defaults."""

import argparse
import asyncio
import shutil
import sqlite3
import sys
import webbrowser
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn
from dotenv import set_key
from rich.console import Console

from src.ledger import Ledger
from src.preferences import BudgetRules
from src.setup_modes import collect, final_step
from src.setup_ui import header

_DASHBOARD_HOST = "127.0.0.1"
_DASHBOARD_PORT = 8000
_DASHBOARD_URL = f"http://{_DASHBOARD_HOST}:{_DASHBOARD_PORT}/"


def _save(env_path: Path, db_path: Path, values: dict[str, str], rules: BudgetRules) -> None:
    if env_path.is_symlink():
        raise OSError("Refusing to replace a linked configuration file")
    # Keep python-dotenv's intermediate rewrites inside the same ignored directory.
    with TemporaryDirectory(dir=env_path.parent, prefix=".env.setup-") as staging:
        temporary = Path(staging) / ".env"
        temporary.touch(mode=0o600)
        if env_path.exists():
            shutil.copyfile(env_path, temporary)
        for key, value in values.items():
            set_key(temporary, key, value, quote_mode="always")
        preferences = Ledger(db_path).preferences
        rules = rules.model_copy(update={"min_annual_savings": preferences.rules().min_annual_savings})
        preferences.save_rules(rules)
        temporary.replace(env_path)


def _summary(values: dict[str, str], rules: BudgetRules) -> tuple[str, ...]:
    sources = ("Google Gmail · Google Calendar" if values["GOOGLE_OAUTH_ENABLED"] == "true"
               else "Mock Gmail · .ics Calendar")
    telegram = "Telegram connected" if values["TELEGRAM_ENABLED"] == "true" else "No Telegram"
    cap = str(rules.monthly_budget_cap).removesuffix(".0")
    hike = str(rules.hike_alert_pct).removesuffix(".0")
    budget = f"{rules.currency} / {cap} / {hike}%"
    return (f"{sources} · {telegram}", f"Currency / monthly cap / hike alert · {budget}",
            "MAX_AUTO_SPEND=0 · DRAFT_ONLY · $0.25 per run")


class WatchtowerServer(uvicorn.Server):
    def __init__(self) -> None:
        super().__init__(uvicorn.Config("src.monitor:app", host=_DASHBOARD_HOST, port=_DASHBOARD_PORT))

    async def startup(self, sockets=None) -> None:
        await super().startup(sockets=sockets)
        if not self.started:
            return
        try:
            if await asyncio.to_thread(webbrowser.open, _DASHBOARD_URL, new=2):
                return
        except (OSError, webbrowser.Error):
            pass
        Console().print(f"Open the BillGate dashboard at {_DASHBOARD_URL}")


def launch() -> int:
    server = WatchtowerServer()
    server.run()
    return 0 if server.started else 1


def main(argv: list[str] | None = None, *, env_path: Path = Path(".env"),
         db_path: Path = Path("billguard.db"), console: Console | None = None) -> int:
    console = console if console is not None else Console()
    header(console)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--defaults", action="store_true",
                        help="Choose sandbox mode and prompt for a free Gemini key (recommended) or offline rules.")
    parser.add_argument("--yes", action="store_true", help="Save offline sandbox defaults without prompts or launch.")
    parser.add_argument("--no-launch", action="store_true", help="Save settings without launching the BillGate dashboard.")
    args = parser.parse_args(argv)
    try:
        mode, values, rules = collect(console, defaults=args.defaults, yes=args.yes, env_path=env_path)
        step = final_step(mode)
        summary = _summary(values, rules)
        _save(env_path, db_path, values, rules)
        if args.yes or args.no_launch:
            step.review(console, summary)
            step.done(console, "Configuration saved")
            return 0
        choice = step.choose((
            ("Launch dashboard", "Open BillGate in your browser."),
            ("Finish setup", "Keep the saved settings and exit."),
        ), notes=(*summary, "Configuration saved. Launch BillGate dashboard now?"))
        step.done(console, "Dashboard requested" if choice == 0 else "Configuration saved")
    except (KeyboardInterrupt, EOFError):
        console.print("└  Setup cancelled.", highlight=False)
        return 130
    except (OSError, sqlite3.Error, ValueError):
        console.print("└  Could not save setup. Check the local .env and ledger permissions.", style="red")
        return 1

    if choice == 0:
        try:
            return launch()
        except OSError:
            console.print("└  Could not start the BillGate dashboard.", style="red")
            return 1
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
