"""Verify Part 1 fail-stop behavior, persistent controls, and safe reset."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from src import agent, bill_actions
from src.ledger import Ledger
from src.policy import GMAIL_DRAFTS, PolicyEngine, PolicyViolation
from src.preferences import BudgetRules
from src.reports import recent_reports
from src.schemas import BillRecord, RawEmail


def _guard(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", " ")
    monkeypatch.setenv("BILLGUARD_VENDOR_CONTACTS", "{}")
    return agent.BillGuard(Ledger(tmp_path / "ledger.db"), offline_extraction=True,
                           offline_pricing=True, notify_webhook=False, trace_dir=tmp_path / "traces",
                           reminder_dir=tmp_path / "reminders", kill_flag=tmp_path / "kill.flag")


def _bill(amount=100):
    return ("Vendor: Example Utility\nInvoice No: TEST-001\n"
            f"Total Due: INR {amount}\nRenewal Date: 2026-12-15\n")


def test_duplicate_invoice_and_repeated_input_stop_before_actions(tmp_path, monkeypatch):
    guard = _guard(tmp_path, monkeypatch)
    path = tmp_path / "bill.txt"
    path.write_text(_bill(), encoding="utf-8")
    assert guard.run(path) == 1

    def forbidden(*args):
        raise AssertionError("A blocked bill reached follow-up actions")

    monkeypatch.setattr(agent, "finish_bill", forbidden)
    assert guard.run(path) == 0
    path.write_text(_bill(200), encoding="utf-8")
    assert guard.run(path) == 1
    blocked, replay, initial = recent_reports(guard.ledger.path)
    assert blocked["blocked_reason"] == "DUPLICATE_CHARGE"
    assert replay["blocked_reason"] == "DUPLICATE_MESSAGE"
    assert all(r["status"] == "BLOCKED" and r["blocked_stage"] == "DEDUPLICATE" for r in (blocked, replay))
    assert initial["status"] == "COMPLETED"
    assert guard.ledger.burn_rate()["INR"]["monthly"] == 100


def test_policy_cost_limit_prevents_any_followup(tmp_path, monkeypatch):
    guard = _guard(tmp_path, monkeypatch)
    path = tmp_path / "bill.txt"
    path.write_text(_bill(), encoding="utf-8")

    def denied(*args):
        raise PolicyViolation("MAX_RUN_COST_USD")

    def forbidden(*args):
        raise AssertionError("An expense-blocked bill reached a reminder")

    monkeypatch.setattr(guard, "_extract", denied)
    monkeypatch.setattr(bill_actions, "create_ics_reminder", forbidden)
    assert guard.run(path) == 1
    report, = recent_reports(guard.ledger.path)
    assert (report["status"], report["blocked_stage"], report["blocked_reason"]) == (
        "BLOCKED", "EXTRACT_BILL_JSON", "MAX_RUN_COST_USD",
    )


def test_allowlist_and_popup_require_no_new_ledger_instance(tmp_path, monkeypatch):
    monkeypatch.setenv("BILLGUARD_VENDOR_CONTACTS", '{"Configured Supplier":"finance@example.invalid"}')
    ledger = Ledger(tmp_path / "ledger.db")
    policy = PolicyEngine(vendor_lookup=ledger.is_vendor_allowed)
    assert all(policy.is_vendor_allowed(vendor) for vendor in (
        "AirNet Fiber Broadband", "StreamPlus Entertainment", "TeleWave Mobile Postpaid",
        "CloudVault Pro Storage", "PulseFit Club", "Netflix", "Example Utility", "Configured Supplier",
    ))
    assert not policy.is_vendor_allowed("New Vendor")
    ledger.add_allowed_vendor(" New Vendor ", "billing@newvendor.example.invalid")
    assert policy.check_action("save_gmail_draft", vendor="new vendor", mailbox=GMAIL_DRAFTS).verdict == "DRAFT_ONLY"
    assert Ledger(ledger.path).vendor_support_email("new vendor") == "billing@newvendor.example.invalid"
    assert ledger.preferences.rules().auto_popup_enabled
    ledger.preferences.save_rules(BudgetRules(auto_popup_enabled=False))
    assert not ledger.preferences.save_rules(BudgetRules(monthly_budget_cap=700)).auto_popup_enabled


def test_reset_preserves_rules_vendors_and_protected_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MOCK_MAIL_DIR", str(tmp_path / "mock_mail"))
    guard = _guard(tmp_path, monkeypatch)
    path = tmp_path / "bill.txt"
    path.write_text(_bill(), encoding="utf-8")
    assert guard.run(path) == 1
    guard.ledger.add_allowed_vendor("New Vendor")
    guard.ledger.preferences.save_rules(BudgetRules(auto_popup_enabled=False))
    guard.ledger.preferences.hold(guard.run_id, "queued", "New Vendor", "review_bill", "Review")
    fixtures = ["mock_mail/INBOX/sample.eml", "mock_mail/INBOX/sample.pdf", "mock_mail/INBOX/sample.seen",
                "mock_mail/Drafts/sample.eml"]
    protected = [".env", "data/catalog.pdf", "traces/guard.ics"]
    for filename in fixtures + protected:
        item = Path(filename)
        item.parent.mkdir(parents=True, exist_ok=True)
        item.write_text("fixture", encoding="utf-8")
    audit = guard.trace
    guard.ledger.reset_records(reminders=guard.reminder_dir)
    assert not any(Path(name).exists() for name in fixtures)
    assert all(Path(name).exists() for name in protected) and audit.exists()
    assert not guard.ledger.burn_rate() and not recent_reports(guard.ledger.path)
    assert not guard.ledger.preferences.pending()
    assert guard.ledger.is_vendor_allowed("New Vendor") and not guard.ledger.preferences.rules().auto_popup_enabled
    assert not list(guard.reminder_dir.glob("*.ics"))


def test_kill_recovers_the_report_for_the_interrupted_bill(tmp_path, monkeypatch):
    from src.audit import Trace
    from src.bill_outcome import persist_interrupted_bill

    guard = _guard(tmp_path, monkeypatch)
    trace = Trace(guard.trace_dir)
    email = RawEmail(message_id="interrupted", sender="", subject="", body="")
    trace.append("DEDUPLICATE", bill_message_id=email.message_id)
    guard.ledger.record_bill(email, BillRecord(vendor="Example Utility", amount=100), defer_completion=True,
                             recorded_at=datetime.now(UTC) - timedelta(days=1))
    trace.append("TOOL_PLAN", llm_model="gemini-3.5-flash-lite", tokens_used=10, cost_usd=.001)
    trace.append("KILLED", policy_verdict="KILLED", tokens_used=10, cost_usd=.001)
    persist_interrupted_bill(guard.ledger.path, trace, "TOOL_PLAN")
    report, = recent_reports(guard.ledger.path)
    assert (report["status"], report["blocked_reason"], report["tokens_used"]) == ("BLOCKED", "KILLED_BY_USER", 10)
    assert guard.ledger.jobs.pending(email.message_id) is None


def test_rejected_tool_aborts_the_rest_of_the_planner(tmp_path, monkeypatch):
    from src.local_extraction import extract_local

    guard = _guard(tmp_path, monkeypatch)
    guard.offline_extraction = False
    path = tmp_path / "bill.txt"
    path.write_text(_bill(), encoding="utf-8")
    monkeypatch.setattr(guard, "_extract", lambda clean, count: (extract_local(clean), "fixture"))

    def planner(extractor, tools, count):
        tools.call("pay_bill", {})
        raise AssertionError("The planner continued after a denied tool")

    monkeypatch.setattr(bill_actions, "run_plan", planner)
    assert guard.run(path) == 1
    report, = recent_reports(guard.ledger.path)
    assert report["status"] == "BLOCKED" and report["blocked_stage"] == "TOOL_OBSERVE"
    assert report["cheaper_plans"] == [] and report["actions_taken"]["reminder_filename"] is None
    assert not list(guard.reminder_dir.glob("*.ics"))


def test_reset_retries_transient_windows_mail_file_lock(tmp_path, monkeypatch):
    from src import reset_records as reset_module

    monkeypatch.setenv("MOCK_MAIL_DIR", str(tmp_path / "mock_mail"))
    guard = _guard(tmp_path, monkeypatch)
    message = tmp_path / "mock_mail" / "INBOX" / "bill.eml"
    message.parent.mkdir(parents=True)
    message.write_bytes(b"fixture")
    original = Path.unlink
    attempts = []

    def unlink(path, *args, **kwargs):
        if path == message:
            attempts.append(path)
            if len(attempts) == 1:
                raise PermissionError("Simulated Windows sharing violation")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(reset_module, "sleep", lambda _: None)
    guard.ledger.reset_records(reminders=guard.reminder_dir)
    assert len(attempts) == 2 and not message.exists()
