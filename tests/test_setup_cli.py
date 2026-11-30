"""Exercise both onboarding paths with real terminal keystrokes and captured screen frames."""

import asyncio
import os
import subprocess
import sys
from io import StringIO
from unittest.mock import Mock

import pytest
from dotenv import dotenv_values
from prompt_toolkit.application import Application, create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from src import setup, setup_modes
from src.ledger import Ledger

ENTER = "\r"
DOWN = "\x1b[B"
SECOND = DOWN + ENTER


def test_help_prints_utf8_banner_without_writing_configuration(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "src.setup", "--help"], cwd=tmp_path,
        env={**os.environ, "PYTHONIOENCODING": "cp1252"}, capture_output=True, check=True,
    )
    help_text = result.stdout.decode("utf-8")
    assert help_text.splitlines()[:3] == [
        "  █▀▀█ ▀█▀ █   █   █▀▀▀ ▄▀▀▄ ▀█▀ █▀▀▀",
        "  █▀▀▄  █  █   █   █ ▀█ █▄▄█  █  █▀▀",
        "  █▄▄█ ▄█▄ █▄▄ █▄▄ █▄▄█ █  █  █  █▄▄▄   v0.1.0",
    ]
    assert "Watchtower Setup · Autonomous bill-auditing agent" in help_text
    assert "Configure BillGate" in help_text and "--defaults" in help_text and "--no-launch" in help_text
    assert not (tmp_path / ".env").exists() and not (tmp_path / "billguard.db").exists()


@pytest.fixture
def wizard(tmp_path, monkeypatch):
    answers, frames = [], []
    transcript = StringIO()
    run = Application.run
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        def capture(app):
            screen = app.renderer.last_rendered_screen
            if screen:
                frames.append("\n".join("".join(row[x].char for x in range(max(row) + 1)).rstrip()
                                        for _, row in sorted(screen.data_buffer.items()) if row))

        def respond(app):
            assert app.erase_when_done
            assert answers, "Unexpected setup prompt"
            answer = answers.pop(0)
            app.after_render += capture

            def send():
                loop = asyncio.get_running_loop()
                chunks = answer if isinstance(answer, tuple) else (answer,)
                for i, chunk in enumerate(chunks):
                    loop.call_later(.04 * (i + 1), pipe.send_text, chunk)
                loop.call_later(3, lambda: app.exit(exception=AssertionError("Setup did not accept input")))

            return run(app, pre_run=send)

        monkeypatch.setattr(Application, "run", respond)

        def start(args, *responses, status=0):
            answers.extend(responses)
            assert setup.main(args, env_path=tmp_path / ".env", db_path=tmp_path / "ledger.db",
                              console=Console(file=transcript, width=120, color_system=None)) == status
            assert not answers
            return transcript.getvalue(), "\n".join(frames)

        yield start


def test_judge_path_layout_and_offline_defaults(wizard, tmp_path):
    transcript, screens = wizard(["--no-launch"], ENTER, SECOND)
    assert """◆  Step 1 of 3 · Choose a mode
│
│  ❯ ● Judge / Sandbox Mode (Recommended)
│      Safe local run with mock data — no live credentials required
│
│    ○ Real User Mode
│      Connects live Gmail, Google Calendar, and Telegram
│
└  ↑/↓ navigate · Enter confirm · Ctrl+C cancel""" in screens
    assert "◆  Step 2 of 3 · Gemini API Key" in screens
    assert "❯ ● Enter Gemini API Key (Recommended)" in screens
    assert "Unlocks live Gemini 3.5 Flash-Lite tool-calling & vision OCR" in screens
    assert "○ Skip Key (Offline Rule Fallback)\n│      Zero-key local mode — deterministic rule extraction only" in screens
    assert "◇  Choose a mode · Judge / Sandbox Mode (Recommended)" in transcript
    assert "◇  Gemini API Key · Offline Rule Fallback" in transcript
    assert "◆  Step 3 of 3 · Confirm & Launch" in transcript and "INR / 5000 / 10%" in transcript
    config = dotenv_values(tmp_path / ".env")
    assert config["MAIL_MODE"] == "mock" and config["LLM_API_KEY"] == config["USER_CITY"] == ""
    assert config["GOOGLE_OAUTH_ENABLED"] == config["TELEGRAM_ENABLED"] == "false"
    assert config["MAX_EMAILS_PER_RUN"] == "10"
    assert Ledger(tmp_path / "ledger.db").preferences.rules().monthly_budget_cap == 5000


def test_interactive_defaults_only_asks_about_gemini_and_masks_input(wizard, tmp_path):
    transcript, screens = wizard(["--defaults", "--no-launch"], ENTER, ("fixture-key-123", ENTER))
    assert "❯ ● Enter Gemini API Key (Recommended)" in screens
    assert dotenv_values(tmp_path / ".env")["LLM_API_KEY"] == "fixture-key-123"
    assert "fixture-key-123" not in screens + transcript
    assert "****" in screens and "••••" in transcript


def test_launch_is_offered_after_saving(wizard, tmp_path, monkeypatch):
    def launch():
        assert (tmp_path / ".env").is_file() and (tmp_path / "ledger.db").is_file()
        return 0

    launch_mock = Mock(side_effect=launch)
    monkeypatch.setattr(setup, "launch", launch_mock)
    _, screens = wizard(["--defaults"], SECOND, ENTER)
    assert "Launch BillGate dashboard now?" in screens and "❯ ● Launch dashboard" in screens
    launch_mock.assert_called_once_with()


def test_real_mode_can_skip_oauth_and_enter_budget_rules(wizard, tmp_path):
    transcript, screens = wizard(["--no-launch"], (DOWN, ENTER), SECOND, ENTER, SECOND, ENTER,
                                "fixture-telegram\r", "12345678\r", "eur\r", "420.50\r", "12.5\r", ENTER)
    for number, title in enumerate(("Choose a mode", "Gemini API Key", "Google OAuth (Gmail + Calendar)",
                                    "Telegram Alerts (Optional)", "Budget Rules & Launch"), 1):
        assert f"◆  Step {number} of 5 · {title}" in screens
    assert "❯ ● Enter Gemini API Key (Recommended)" in screens and "○ Skip Key (Offline Rule Fallback)" in screens
    assert "credentials.json is missing" in screens and "@BotFather" in screens and "@userinfobot" in screens
    assert "◇  Google OAuth (Gmail + Calendar) · Skipped" in transcript
    rules = Ledger(tmp_path / "ledger.db").preferences.rules()
    assert (rules.currency, rules.monthly_budget_cap, rules.hike_alert_pct, rules.trial_alert_days) == ("EUR", 420.5, 12.5, 5)
    config = dotenv_values(tmp_path / ".env")
    assert config["MAIL_MODE"] == "mock" and config["GOOGLE_OAUTH_ENABLED"] == "false"
    assert config["TELEGRAM_ENABLED"] == "true" and config["TELEGRAM_BOT_TOKEN"] == "fixture-telegram"
    assert config["TELEGRAM_CHAT_ID"] == "12345678" and "fixture-telegram" not in transcript + screens


def test_real_mode_connects_google_and_can_skip_telegram(wizard, tmp_path, monkeypatch):
    credentials, token = tmp_path / "credentials.json", tmp_path / "token.json"
    credentials.write_text("{}", encoding="utf-8")

    def authorize(*, paths, kill_flag):
        assert paths == (credentials, token) and kill_flag == tmp_path / "kill.flag"
        token.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(setup_modes, "authorize_google", authorize)
    transcript, screens = wizard(["--no-launch"], SECOND, ENTER, "fixture-gemini\r", ENTER, SECOND,
                                "USD\r", ENTER, "12\r", "New York\r")
    config = dotenv_values(tmp_path / ".env")
    assert token.is_file() and config["MAIL_MODE"] == "real" and config["GOOGLE_OAUTH_ENABLED"] == "true"
    assert config["LLM_API_KEY"] == "fixture-gemini" and config["TELEGRAM_ENABLED"] == "false"
    assert config["USER_CITY"] == "New York"
    rules = Ledger(tmp_path / "ledger.db").preferences.rules()
    assert (rules.currency, rules.monthly_budget_cap, rules.hike_alert_pct, rules.user_city) == ("USD", 5000, 12, "New York")
    assert "Gmail + Calendar Connected" in transcript and "fixture-gemini" not in transcript + screens


def test_ctrl_c_preserves_existing_configuration(wizard, tmp_path):
    env = tmp_path / ".env"
    env.write_bytes(b"PROJECT_NOTE=keep\n")
    transcript, _ = wizard([], ENTER, "\x03", status=130)
    assert "Setup cancelled." in transcript and env.read_bytes() == b"PROJECT_NOTE=keep\n"
    assert not (tmp_path / "ledger.db").exists()


def test_gmail_app_password_checks_inbox_before_saving_and_preserves_other_settings(wizard, tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_ENABLED=true\nUSER_CITY=Pune\n")
    verify = Mock(side_effect=[setup_modes.IMAPFailure("login failed"), None])
    monkeypatch.setattr(setup_modes, "verify_gmail_inbox", verify)
    transcript, frames = wizard(["--gmail-app-password"], "fixture@example.org\r", "aaaa bbbb cccc dddd\r",
                                "fixture@example.org\r", "dddd cccc bbbb aaaa\r")
    assert verify.call_count == 2 and verify.call_args.args == ("fixture@example.org", "ddddccccbbbbaaaa")
    saved = dotenv_values(env)
    assert saved["MAIL_MODE"] == "gmail" and saved["IMAP_HOST"] == "imap.gmail.com"
    assert saved["TELEGRAM_ENABLED"] == "true" and saved["USER_CITY"] == "Pune"
    assert saved["IMAP_APP_PASSWORD"] == "ddddccccbbbbaaaa" and "dddd cccc" not in transcript + frames
    assert not (tmp_path / "ledger.db").exists()
