"""Collect sandbox and live settings for Watchtower setup."""

import os
from decimal import Decimal, InvalidOperation
from pathlib import Path

from dotenv import dotenv_values
from rich.live import Live
from rich.text import Text

from src.google_auth import GoogleSyncError
from src.google_sync import authorize_google
from src.plan_comparison import DEFAULT_CITY, clean_city
from src.preferences import BudgetRules
from src.setup_ui import ACCENT, Step

MODEL = "gemini-3.5-flash-lite"
MODES = (
    ("Judge / Sandbox Mode (Recommended)", "Safe local run with mock data — no live credentials required"),
    ("Real User Mode", "Connects live Gmail, Google Calendar, and Telegram"),
)
GOOGLE_GUIDE = (
    "1. In Google Cloud Console, enable the Gmail API and Google Calendar API.",
    "2. In Google Auth Platform → Audience, add your Gmail as a test user.",
    "3. Download a Desktop app OAuth client as credentials.json in the project folder.",
    "4. Choose Connect and approve Gmail and Calendar access in your browser.",
)
TELEGRAM_GUIDE = (
    "1. Message @BotFather and use /newbot to get a bot token.",
    "2. Open @userinfobot to find your numeric private chat ID.",
    "3. Start a private chat with your BillGate bot.",
)


def _secret(step, label):
    def validate(value):
        if not value or any(char in value for char in "\r\n\x00"):
            return "Enter a nonempty, single-line value."

    return step.read(label, secret=True, validate=validate)


def _number(step, label, default, maximum):
    def validate(text):
        try:
            value = Decimal(text)
        except InvalidOperation:
            return "Enter a number."
        if not value.is_finite() or not 0 <= value <= maximum:
            return f"Enter a value from 0 to {maximum:,}."

    return float(Decimal(step.read(label, default=default, validate=validate)))


def _google(step, env_path, console):
    existing = dotenv_values(env_path, interpolate=False)
    paths = tuple(env_path.parent / (os.getenv(key) or existing.get(key) or filename)
                  for key, filename in (("GOOGLE_CREDENTIALS_PATH", "credentials.json"),
                                        ("GOOGLE_TOKEN_PATH", "token.json")))
    issue = ""
    while True:
        check = (f"Found {paths[0].name}." if paths[0].is_file()
                 else f"{paths[0].name} is missing. Place the file, then choose Connect to re-check.")
        skip = step.choose((
            ("Connect Google OAuth", f"Open browser authorization and save {paths[1].name}."),
            ("Skip Google OAuth", "Use Mock Gmail and a local .ics calendar."),
        ), notes=(*GOOGLE_GUIDE, issue or check))
        if skip:
            return False
        if paths[0].is_file():
            try:
                waiting = Text.assemble((step.heading(), f"bold {ACCENT}"),
                                        "\n│  Waiting for Google authorization in your browser.\n└  Ctrl+C cancel")
                with Live(waiting, console=console, transient=True, auto_refresh=False):
                    authorize_google(paths=paths, kill_flag=env_path.parent / "kill.flag")
                return True
            except GoogleSyncError as error:
                issue = str(error)
            except ImportError:
                issue = "Install the Google OAuth dependencies and retry."


def _telegram(step, values):
    if step.choose((
        ("Configure Telegram", "Receive alerts and review approvals in your private chat."),
        ("Skip Telegram", "Leave bot credentials blank in the saved configuration."),
    ), notes=TELEGRAM_GUIDE):
        return False

    def valid_chat(value):
        if not (value.isascii() and value.isdecimal() and len(value) <= 19 and 0 < int(value) < 2**63):
            return "Enter your numeric private chat ID."

    token = _secret(step, "Telegram bot token")
    chat = step.read("Telegram chat ID", validate=valid_chat)
    values.update(TELEGRAM_ENABLED="true", TELEGRAM_BOT_TOKEN=token, TELEGRAM_CHAT_ID=chat)
    return True


def _budget(step):
    def currency_error(value):
        if value.upper() not in ("INR", "USD", "EUR", "GBP"):
            return "Choose INR, USD, EUR or GBP."

    currency = step.read("Currency", default="INR", validate=currency_error).upper()
    cap = _number(step, "Monthly cap", "5000", 10**9)
    hike = _number(step, "Price hike (%)", "10", 1000)

    def city_error(value):
        if value and not clean_city(value):
            return "Enter a city name only."

    city = step.read("Optional city", notes=("Press Enter to use the default search location.",),
                     validate=city_error)
    return BudgetRules(currency=currency, monthly_budget_cap=cap, hike_alert_pct=hike, user_city=clean_city(city))


def collect(console, *, defaults, yes, env_path: Path):
    choose_mode = Step(1, 3, "Choose a mode")
    selected = 0 if defaults or yes else choose_mode.choose(MODES, totals=(3, 5))
    choose_mode.done(console, MODES[selected][0])
    judge = selected == 0
    total = 3 if judge else 5
    values = dict(MAIL_MODE="mock", GOOGLE_OAUTH_ENABLED="false", TELEGRAM_ENABLED="false",
                  TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="", LLM_MODEL=MODEL, LLM_API_KEY="",
                  MAX_AUTO_SPEND="0", MAX_RUN_COST_USD="0.25", MAX_EMAILS_PER_RUN="10", USER_CITY="")
    gemini = Step(2, total, "Gemini API Key")
    if not yes and gemini.choose((
        ("Enter Gemini API Key (Recommended)",
         "Unlocks live Gemini 3.5 Flash-Lite tool-calling & vision OCR (free tier at aistudio.google.com · ~$0.001/run)"),
        ("Skip Key (Offline Rule Fallback)", "Zero-key local mode — deterministic rule extraction only"),
    )) == 0:
        values.update(LLM_API_KEY=_secret(gemini, "Gemini API key"), MOCK_MAIL_USE_GEMINI="true")
        gemini.done(console, "Key configured ••••")
    else:
        values.update(LLM_API_KEY_FALLBACK="", MOCK_MAIL_USE_GEMINI="false")
        gemini.done(console, "Offline Rule Fallback")

    if judge:
        return "judge", values, BudgetRules(currency="INR", monthly_budget_cap=5000, user_city="")

    google = Step(3, total, "Google OAuth (Gmail + Calendar)")
    if _google(google, env_path, console):
        values.update(MAIL_MODE="real", GOOGLE_OAUTH_ENABLED="true")
        google.done(console, "Gmail + Calendar Connected")
    else:
        google.done(console, "Skipped · Mock Gmail")
    telegram = Step(4, total, "Telegram Alerts (Optional)")
    telegram.done(console, "Configured" if _telegram(telegram, values) else "Skipped")
    rules = _budget(final_step("real"))
    values["USER_CITY"] = rules.user_city or (DEFAULT_CITY if rules.currency == "INR" else "")
    return "real", values, rules


def final_step(mode):
    return Step(3, 3, "Confirm & Launch") if mode == "judge" else Step(5, 5, "Budget Rules & Launch")
