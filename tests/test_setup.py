import asyncio
from io import StringIO
from unittest.mock import Mock

from dotenv import dotenv_values
from rich.console import Console

from src import setup
from src.ledger import Ledger
from src.preferences import BudgetRules


def run_wizard(tmp_path, args):
    output = StringIO()
    result = setup.main(args, env_path=tmp_path / ".env", db_path=tmp_path / "ledger.db",
                        console=Console(file=output, width=120, color_system=None))
    assert result == 0
    return output.getvalue()


def test_defaults_yes_saves_judge_config_without_prompts_or_launch(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("# keep this\nPROJECT_NOTE='keep me'\nMAX_AUTO_SPEND=99\n"
                   "LLM_API_KEY_FALLBACK=old-key\nTELEGRAM_BOT_TOKEN=old-token\n",
                   encoding="utf-8")
    Ledger(tmp_path / "ledger.db").preferences.save_rules(
        BudgetRules(currency="EUR", min_annual_savings=250, auto_popup_enabled=False)
    )
    for method in ("choose", "read"):
        monkeypatch.setattr("src.setup_ui.Step." + method, Mock(side_effect=AssertionError("unexpected prompt")))
    launch = Mock()
    monkeypatch.setattr(setup, "launch", launch)
    output = run_wizard(tmp_path, ["--defaults", "--yes"])
    values = dotenv_values(env)
    assert values["PROJECT_NOTE"] == "keep me" and "# keep this" in env.read_text()
    assert {name: values[name] for name in ("MAIL_MODE", "LLM_MODEL", "MAX_AUTO_SPEND", "MAX_RUN_COST_USD")} == {
        "MAIL_MODE": "mock", "LLM_MODEL": "gemini-3.5-flash-lite",
        "MAX_AUTO_SPEND": "0", "MAX_RUN_COST_USD": "0.25",
    }
    assert values["LLM_API_KEY"] == values["LLM_API_KEY_FALLBACK"] == ""
    assert values["TELEGRAM_ENABLED"] == "false"
    rules = Ledger(tmp_path / "ledger.db").preferences.rules()
    assert (rules.currency, rules.monthly_budget_cap, rules.hike_alert_pct, rules.trial_alert_days) == ("INR", 5000, 10, 5)
    assert rules.min_annual_savings == 250 and not rules.auto_popup_enabled
    assert "Watchtower Setup · Autonomous bill-auditing agent" in output
    assert "◆  Step 3 of 3 · Confirm & Launch" in output
    assert "│  Mock Gmail · .ics Calendar · No Telegram" in output
    assert "MAX_AUTO_SPEND=0 · DRAFT_ONLY" in output
    assert values["TELEGRAM_BOT_TOKEN"] == "" and "old-token" not in output and "old-key" not in output
    launch.assert_not_called()


def test_opens_dashboard_only_when_uvicorn_is_ready(monkeypatch):
    opened = Mock(return_value=True)
    monkeypatch.setattr("webbrowser.open", opened)

    async def startup(server, sockets=None):
        opened.assert_not_called()
        server.started = True

    monkeypatch.setattr("uvicorn.Server.startup", startup)
    server = setup.WatchtowerServer()
    asyncio.run(server.startup())
    opened.assert_called_once_with("http://127.0.0.1:8000/", new=2)


def test_skips_browser_when_uvicorn_does_not_start(monkeypatch):
    opened = Mock()
    monkeypatch.setattr("webbrowser.open", opened)

    async def startup(server, sockets=None):
        server.started = False

    monkeypatch.setattr("uvicorn.Server.startup", startup)
    asyncio.run(setup.WatchtowerServer().startup())
    opened.assert_not_called()
