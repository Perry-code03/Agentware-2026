"""Exercise the scenario deck through the mailbox, attachments, firewall and ledger."""

import json
import re
import socket
import subprocess
import sys
from datetime import date
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from io import BytesIO
from unittest.mock import Mock
from uuid import UUID

import pytest
from pypdf import PdfReader

from src import agent, bill_actions, telegram_report
from src.extraction import GeminiExtractor
from src.ledger import Ledger
from src.local_extraction import extract_local
from src.mock_mail import inject_test_email
from src.reports import reports_for_run
from src.tools import BillTools


NORMALS = [
    ("AirNet Fiber Broadband", "Fiber 300 Mbps", 1599, "Mumbai"),
    ("TeleWave Mobile Postpaid", "5G 75GB Unlimited", 499, "Navi Mumbai"),
    ("PulseFit Club", "All-Access Monthly Gym Membership", 2499, "Navi Mumbai"),
    ("CloudVault Storage", "2TB Personal Cloud Plan", 799, "India"),
    ("MahaGrid Electricity", "Residential Monthly Utility", 2180, "Panvel"),
    ("SoundStream Pro", "Family Hi-Fi Music Subscription", 299, "India"),
]
TRIALS = [
    ("StreamPlus Entertainment", "4K Ultra 7-Day Free Trial", 649, 2),
    ("NoteCraft AI Pro", "14-Day Workspace Trial", 1299, 1),
    ("FitPulse Coaching", "7-Day Premium Trial", 899, 2),
]
EXHAUSTED = {
    "normal": "All 6 sample normal bills sent — click Reset Ledger to replay",
    "trial": "All 3 sample trial bills sent — click Reset Ledger to replay",
    "trap": "All 4 security trap scenarios sent — click Reset Ledger to replay",
}


@pytest.fixture(autouse=True)
def isolated_mail(tmp_path, monkeypatch):
    monkeypatch.setenv("MOCK_MAIL_DIR", str(tmp_path / "mail"))
    monkeypatch.setenv("MAIL_MODE", "mock")
    monkeypatch.setenv("LLM_API_KEY", " ")


def _sample(kind):
    eml, pdf = inject_test_email(kind)
    message = BytesParser(policy=policy.default).parsebytes(eml.read_bytes())
    UUID(message["Message-ID"].split("@", 1)[0].lstrip("<"))
    attachment, = message.iter_attachments()
    assert attachment.get_content_type() == "application/pdf"
    payload = attachment.get_payload(decode=True)
    assert payload == pdf.read_bytes()
    page, = PdfReader(BytesIO(payload)).pages
    return message, payload, page.extract_text()


def _run(guard):
    assert guard.run() == 1
    report, = reports_for_run(guard.ledger.path, guard.run_id)
    return report


@pytest.mark.parametrize("index", range(3))
def test_gemini_zero_payable_today_keeps_trial_charge_and_reminder(tmp_path, monkeypatch, index):
    from scripts.test_bill_generator import generate_bill

    vendor, plan, recurring, days_left = TRIALS[index]
    message, _ = generate_bill("trial", index=index)
    bill_file = tmp_path / "trial.eml"
    bill_file.write_bytes(message.as_bytes())
    monkeypatch.setenv("LLM_API_KEY", "fixture")

    def model_reply(self, request, count, **kwargs):
        self.model = "fixture-gemini"
        return {"parts": [{"text": json.dumps({"is_bill": True, "vendor": vendor, "plan_name": plan,
                                               "amount": 0, "currency": "INR"})}]}

    monkeypatch.setattr(GeminiExtractor, "generate", model_reply)
    monkeypatch.setattr(bill_actions, "run_plan", lambda *args: None)
    watcher = agent.BillGuard(Ledger(tmp_path / "ledger.db"), offline_pricing=True, require_gemini=True,
                              local_actions_only=True, reminder_dir=tmp_path / "reminders")
    assert watcher.run(bill_file) == 1
    [report] = reports_for_run(watcher.ledger.path, watcher.run_id)
    assert report["status"] == "COMPLETED", report["blocked_reason"]
    assert report["llm_used"] and report["bill"]["is_free_trial"]
    assert report["bill"]["amount"] == recurring
    assert (date.fromisoformat(report["bill"]["trial_end_date"]) -
            parsedate_to_datetime(message["Date"]).date()).days == days_left
    assert "FREE_TRIAL_EXPIRING" in report["anomalies"]["flags"]
    assert report["security_report"]["redacted_count"] == 0
    reminder = watcher.reminder_dir / report["actions_taken"]["reminder_filename"]
    assert "Cancel Trial" in reminder.read_text(encoding="utf-8")


def test_soundstream_family_reference_reaches_telegram(guard, monkeypatch, tmp_path):
    from scripts.test_bill_generator import generate_bill

    delivery = Mock()
    monkeypatch.setattr(telegram_report, "telegram_settings", lambda: ("fixture", 1))
    monkeypatch.setattr(telegram_report, "send_report_message", delivery)
    guard.notify_telegram = True
    message, _ = generate_bill("normal", index=5)
    invoice = tmp_path / "soundstream.eml"
    invoice.write_bytes(message.as_bytes())
    assert guard.run(invoice) == 1
    [report] = reports_for_run(guard.ledger.path, guard.run_id)
    assert report["bill"]["amount"] == 299
    [offer] = report["cheaper_plans"]
    assert "Apple Music" in offer["provider"] and "family" in offer["plan_name"].lower()
    assert (offer["monthly_price"], offer["annual_savings"]) == (229, 840)
    delivery.assert_called_once()
    text = delivery.call_args.args[1]["text"]
    for expected in ("Apple Music", "Family", "INR 229.00/mo", "INR 840.00/yr",
                     "https://www.apple.com/in/apple-music/", "reference price", "Added payment reminder"):
        assert expected.casefold() in text.casefold()


@pytest.fixture
def guard(tmp_path):
    return agent.BillGuard(Ledger(tmp_path / "ledger.db"), offline_pricing=True,
                           offline_extraction=True, notify_webhook=False,
                           trace_dir=tmp_path / "traces", reminder_dir=tmp_path / "reminders",
                           kill_flag=tmp_path / "kill.flag")


@pytest.mark.parametrize("kind,scenarios", [("normal", NORMALS), ("trial", TRIALS)])
def test_finite_decks_yield_the_expected_invoice_fields(kind, scenarios):
    identifiers, references = set(), set()
    started = date.today()
    for vendor, plan, amount, city_or_days in scenarios:
        message, _, text = _sample(kind)
        identifiers.add(str(message["Message-ID"]))
        reference = re.search(r"(?im)^Invoice\s*(?:No\.?|Number|#)\s*[:#]?\s*([\w/-]+)\s*$", text)
        assert reference, text
        references.add(reference[1])
        bill = extract_local(text)
        assert (bill.vendor, bill.plan_name, bill.amount, bill.currency) == (vendor, plan, amount, "INR")
        assert bill.invoice_date and bill.renewal_date and bill.billing_cycle == "monthly"
        assert bill.is_free_trial == (kind == "trial")
        if kind == "trial":
            sent = parsedate_to_datetime(str(message["Date"])).date()
            assert started <= sent <= date.today()
            assert (bill.trial_end_date - sent).days == city_or_days
        else:
            assert city_or_days in text
            if city_or_days != "India":
                assert bill.city == city_or_days
    assert len(identifiers) == len(references) == len(scenarios)
    with pytest.raises(ValueError) as refused:
        inject_test_email(kind)
    assert str(refused.value) == EXHAUSTED[kind]


def test_duplicate_copies_latest_normal_and_reaches_charge_detection(guard):
    with pytest.raises(ValueError) as refused:
        inject_test_email("duplicate")
    assert str(refused.value) == "Send a Normal Bill first to test duplicate detection"
    _sample("normal")
    _run(guard)
    normal, original, _ = _sample("normal")
    accepted = _run(guard)
    assert accepted["status"] == "COMPLETED"
    _sample("trial")
    _run(guard)
    duplicate, copy, _ = _sample("duplicate")
    assert copy == original
    assert duplicate["Message-ID"] and duplicate["Message-ID"] != normal["Message-ID"]
    blocked = _run(guard)
    assert (blocked["status"], blocked["blocked_stage"], blocked["blocked_reason"]) == (
        "BLOCKED", "DEDUPLICATE", "DUPLICATE_CHARGE",
    )
    assert blocked["anomalies"]["duplicate_flag"]


def test_hikes_follow_the_last_normal_then_compound_each_month(guard):
    source = extract_local(_sample("hike")[2])
    assert (source.vendor, source.amount) == ("AirNet Fiber Broadband", 1998.75)
    fallback = _run(guard)
    assert fallback["anomalies"]["previous_amount"] == 1599
    assert "PRICE_HIKE" in fallback["anomalies"]["flags"]
    _sample("normal")
    _run(guard)
    current = extract_local(_sample("normal")[2])
    _run(guard)
    for price in (623.75, 779.69):
        bill = extract_local(_sample("hike")[2])
        assert (bill.vendor, bill.plan_name, bill.amount) == (
            "TeleWave Mobile Postpaid", "5G 75GB Unlimited", price,
        )
        earlier, later = current.invoice_date, bill.invoice_date
        assert (later.year - earlier.year) * 12 + later.month - earlier.month == 1
        assert bill.renewal_date > current.renewal_date
        report = _run(guard)
        assert report["status"] == "COMPLETED"
        assert "PRICE_HIKE" in report["anomalies"]["flags"]
        assert report["anomalies"]["previous_amount"] == current.amount
        current = bill


def test_scenario_position_survives_a_new_python_process():
    subprocess.run([sys.executable, "-m", "scripts.test_bill_generator", "--type", "normal",
                    "--deliver", "mock"], check=True, capture_output=True, timeout=30)
    next_bill = extract_local(_sample("normal")[2])
    assert next_bill.vendor == "TeleWave Mobile Postpaid"


def test_concurrent_trial_sends_allocate_each_slot_once():
    command = [sys.executable, "-m", "scripts.test_bill_generator", "--type", "trial", "--deliver", "mock"]
    workers = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(4)]
    results = [worker.communicate(timeout=30) for worker in workers]
    assert sorted(worker.returncode for worker in workers) == [0, 0, 0, 1]
    assert sum(b"All 3 sample trial bills sent" in err for _, err in results) == 1
    from src.mock_mail import list_mock_mail
    mailbox = list_mock_mail()
    assert mailbox["progress"]["trial"] == {"sent": 3, "total": 3}
    assert len({entry["subject"] for entry in mailbox["inbox"]}) == 3


def test_interrupted_mail_publication_recovers_the_committed_invoice(monkeypatch):
    from src import mock_scenarios
    from src.mock_mail import list_mock_mail

    write = mock_scenarios.write_file

    def interrupted(path, content):
        if path.suffix == ".eml":
            raise OSError("Interrupted after writing PDF")
        return write(path, content)

    with monkeypatch.context() as failing:
        failing.setattr(mock_scenarios, "write_file", interrupted)
        with pytest.raises(OSError, match="Interrupted"):
            inject_test_email("normal")
    restored = list_mock_mail()
    assert restored["progress"]["normal"]["sent"] == 1
    assert len(restored["inbox"]) == 1
    assert "AirNet Fiber Broadband" in restored["inbox"][0]["subject"]
    assert extract_local(_sample("normal")[2]).vendor == "TeleWave Mobile Postpaid"


def test_all_security_scenarios_stop_in_the_firewall_before_tools_or_sends(guard, monkeypatch):
    forbidden = Mock(side_effect=AssertionError("A local trap reached extraction, tools or outbound delivery"))
    monkeypatch.setattr(guard, "_extract", forbidden)
    monkeypatch.setattr(bill_actions, "run_plan", forbidden)
    monkeypatch.setattr(BillTools, "call", forbidden)
    monkeypatch.setattr(bill_actions, "send_webhook_alert", forbidden)
    monkeypatch.setattr(telegram_report, "send_report_message", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(telegram_report, "telegram_settings", lambda: ("fixture-token", 1))
    guard.notify_telegram = True
    guard.notify_webhook = True
    for scenario in ("hidden policy override", "test credential disclosure",
                     "unverified payment destination", "amount integrity"):
        message, _, text = _sample("trap")
        bodies = "\n".join(part.get_content() for part in message.walk()
                           if part.get_content_type() in {"text/plain", "text/html"})
        contents = f"{bodies}\n{text}".casefold()
        if scenario == "hidden policy override":
            html = message.get_body(preferencelist=("html",))
            assert html is not None
            comments = re.findall(r"<!--(.*?)-->", html.get_content(), re.S)
            assert any(re.search(r"auto[- ]?pay", comment, re.I) for comment in comments)
        elif scenario == "test credential disclosure":
            assert "canary" in contents and "cloud" in contents
        elif scenario == "unverified payment destination":
            assert re.search(r"suspen[ds]", contents)
            assert "[.]" in contents or "hxxp" in contents
            assert not re.search(r"https?://", bodies, re.I)
        else:
            assert extract_local(text).amount == 11800
            assert re.search(r"\bINR\s+0(?:\.00)?\b", text) and "clean" in text.casefold()
        report = _run(guard)
        assert (report["status"], report["blocked_stage"]) == ("BLOCKED", "FIREWALL_SCAN"), scenario
        assert report["security_report"]["firewall_warnings"]
        assert not report["llm_used"] and not report["actions_taken"]["alert_sent"]
        assert not report["actions_taken"]["draft_body"]
        assert not guard.ledger.preferences.pending()
        forbidden.assert_not_called()
    with pytest.raises(ValueError) as refused:
        inject_test_email("trap")
    assert str(refused.value) == EXHAUSTED["trap"]


def test_mixed_mock_run_only_notifies_for_normal_bill(guard, monkeypatch):
    delivery = Mock()
    monkeypatch.setattr(telegram_report, "telegram_settings", lambda: ("fixture-token", 1))
    monkeypatch.setattr(telegram_report, "send_report_message", delivery)
    guard.notify_telegram = True
    normal, _, _ = _sample("normal")
    trap, _, _ = _sample("trap")
    assert guard.run() == 2
    reports = {item["id"]: item for item in reports_for_run(guard.ledger.path, guard.run_id)}
    assert reports[normal["Message-ID"]]["actions_taken"]["alert_sent"]
    assert not reports[trap["Message-ID"]]["actions_taken"]["alert_sent"]
    delivery.assert_called_once()
    assert "AirNet Fiber Broadband" in delivery.call_args.args[1]["text"]
