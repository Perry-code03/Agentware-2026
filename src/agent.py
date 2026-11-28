"""Run BillGuard's unattended pipeline from Gmail or a local bill."""

import argparse
import imaplib
import asyncio
from pathlib import Path

from dotenv import load_dotenv

from src.actions import create_ics_reminder, save_gmail_draft, send_webhook_alert, vendor_contacts
from src.audit import Trace
from src.extraction import GeminiError, GeminiExtractor, extract_local, gemini_key
from src.firewall import sanitize_bill_text
from src.ledger import Ledger
from src.policy import GMAIL_DRAFTS, MAX_EMAILS_PER_RUN, PolicyEngine, PolicyViolation
from src.pricing import bill_category, find_cheaper_plans, summarize_plans
from src.schemas import BillRecord, RawEmail
from src.watcher import fetch_unread_bills_imap, load_local_file


class RunStopped(RuntimeError):
    pass


class BillGuard:
    def __init__(
        self, ledger: Ledger, *, offline_extraction: bool = False,
        local_actions_only: bool = False, trace_dir: Path = Path("traces"),
        reminder_dir: Path = Path("reminders"), kill_flag: Path = Path("kill.flag"),
        run_id: str | None = None, notify_webhook: bool = True,
    ) -> None:
        self.ledger = ledger
        self.offline_extraction = offline_extraction or not gemini_key()
        self.local_actions_only = local_actions_only
        self.notify_webhook = notify_webhook
        self.reminder_dir = reminder_dir
        self.kill_flag = kill_flag
        self.trace_dir = trace_dir
        self.requested_run_id = run_id
        self.contacts = vendor_contacts()
        self.policy = PolicyEngine(self.contacts)
        self.extractor = GeminiExtractor(self.policy, self._log_extraction_policy)

    def _start_trace(self) -> None:
        self.audit = Trace(self.trace_dir, self.requested_run_id)
        self.run_id = self.audit.run_id
        self.trace = self.audit.path

    def _event(self, state: str, detail: str = "", **fields) -> None:
        self.audit.append(state, detail, tokens_used=self.extractor.tokens,
                          cost_usd=float(self.extractor.cost), **fields)
        print(f"{state}: {detail}" if detail else state, flush=True)

    def _log_extraction_policy(self, operation: str) -> None:
        self._event("EXTRACT_BILL_JSON", operation, policy_verdict="ALLOW")
        self._check_kill()

    def _check_kill(self) -> None:
        if self.kill_flag.exists():
            raise RunStopped

    def _state(self, name: str) -> None:
        self._check_kill()
        self._event(name)

    def _authorize(self, action: str, **kwargs) -> bool:
        try:
            decision = self.policy.check_action(action, **kwargs)
        except PolicyViolation as error:
            decision = error.decision
        self._event("POLICY_CHECK", action, policy_verdict=decision.verdict,
                    rule_triggered=decision.rule_triggered)
        return decision.verdict != "BLOCK"

    def run(self, path: str | Path | None = None) -> int:
        self.extractor = GeminiExtractor(self.policy, self._log_extraction_policy)
        self._start_trace()
        try:
            self._state("INGEST")
            action = "load_local_file" if path else "fetch_unread_bills_imap"
            self._event("INGEST", action, policy_verdict=self.policy.check_action(action).verdict)
            self._check_kill()
            emails = ([load_local_file(path)] if path
                      else fetch_unread_bills_imap(is_processed=self.ledger.is_processed))
            self._check_kill()
            count = 0
            for email in emails[:MAX_EMAILS_PER_RUN]:
                self._state("DEDUPLICATE")
                if self.ledger.is_processed(email.message_id):
                    self._event("DEDUPLICATE", "Message already recorded")
                    continue
                self._process(email, count)
                count += 1
            self._check_kill()
            self._event("COMPLETE", f"{count} bill(s) processed")
            return count
        except (RunStopped, KeyboardInterrupt):
            self._event("KILLED", "Run stopped", policy_verdict="KILLED", event="KILLED_BY_USER")
            return 0
        except PolicyViolation as error:
            self._event("POLICY_CHECK", "Run blocked", policy_verdict="BLOCK",
                        rule_triggered=error.decision.rule_triggered)
            raise
        except Exception as error:
            self._event("FAILED", str(error) if isinstance(error, (GeminiError, ValueError)) else type(error).__name__)
            raise

    def _process(self, email: RawEmail, count: int) -> None:
        self._state("FIREWALL_SCAN")
        clean, warnings = sanitize_bill_text(email.body, is_html=email.is_html)
        if email.attachment_text:
            attachment, attachment_warnings = sanitize_bill_text(email.attachment_text, is_html=False)
            clean += "\n" + attachment
            warnings.extend(attachment_warnings)
        self._event("FIREWALL_SCAN", f"{len(warnings)} warning(s)", security_warnings=warnings,
                    policy_verdict="REDACTED" if warnings else None)

        self._state("EXTRACT_BILL_JSON")
        bill = extract_local(clean) if self.offline_extraction else self.extractor.extract(clean, count)
        model = "local parser" if self.offline_extraction else self.extractor.model
        self._event("EXTRACT_BILL_JSON", f"Validated bill record with {model}")
        self._state("LEDGER_ANOMALY_CHECK")
        flags = self.ledger.record_bill(email, bill)
        if flags is None:
            self._event("LEDGER_ANOMALY_CHECK", "Message recorded by another run")
            return
        self._event("LEDGER_ANOMALY_CHECK", ", ".join(flags) or "No anomalies",
                    bill={"vendor": bill.vendor, "plan": bill.plan_name, "currency": bill.currency,
                          "amount": bill.amount, "cycle": bill.billing_cycle, "flags": flags},
                    burn=self.ledger.burn_rate())

        self._state("FIND_CHEAPER_PLANS")
        decision = self.policy.check_action("find_cheaper_plans")
        self._event("FIND_CHEAPER_PLANS", "Price lookup", policy_verdict=decision.verdict)
        self._check_kill()
        category = bill_category(bill)
        plans = (find_cheaper_plans(bill.vendor, category, bill.amount, bill.currency)
                 if category and bill.billing_cycle.casefold() == "monthly" else [])
        summary = summarize_plans(bill, flags, plans)
        self._event("FIND_CHEAPER_PLANS", summary, pricing_sources=sorted(
            {plan.source for plan in plans if plan.source}
        ))

        self._state("POLICY_CHECK")
        reminder = self._authorize("create_ics_reminder")
        draft = alert = False
        if not self.local_actions_only:
            if flags or plans:
                draft = self._authorize("save_gmail_draft", vendor=bill.vendor, mailbox=GMAIL_DRAFTS)
            alert = self.notify_webhook and self._authorize("send_webhook_alert")
        self._state("EXECUTE_ACTIONS")
        if reminder:
            file = create_ics_reminder(bill, directory=self.reminder_dir)
            if file:
                self._event("EXECUTE_ACTIONS", f"Reminder written to {file}", reminder_path=str(file.resolve()))
        self._check_kill()
        if draft and self._try_delivery(
            save_gmail_draft, self.contacts[bill.vendor.strip().casefold()],
            "Request to review my subscription", self._draft_body(bill, flags), vendor=bill.vendor,
        ):
            self._event("EXECUTE_ACTIONS", "Gmail draft saved")
        self._check_kill()
        if alert and self._try_delivery(send_webhook_alert, summary):
            self._event("EXECUTE_ACTIONS", "Phone alert sent")
        self._check_kill()

    def _try_delivery(self, deliver, *args, **kwargs) -> bool:
        try:
            return deliver(*args, **kwargs)
        except (imaplib.IMAP4.error, OSError, RuntimeError, ValueError) as error:
            self._event("EXECUTE_ACTIONS", f"{deliver.__name__} failed",
                        error_type=type(error).__name__)
            return False

    @staticmethod
    def _draft_body(bill: BillRecord, flags: list[str]) -> str:
        reason = "Please review the charges and explain any changes." if flags else ""
        return (f"Hello,\n\nMy {bill.billing_cycle} bill is {bill.currency} {bill.amount:,.2f}. "
                f"{reason} Could you share any lower-cost plans I qualify for?\n\nThank you.\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one BillGuard watch cycle.")
    files = parser.add_mutually_exclusive_group()
    files.add_argument("--eml-file", type=Path)
    files.add_argument("--pdf-file", type=Path)
    parser.add_argument("--no-llm-fallback", action="store_true", help="Extract locally without Gemini.")
    parser.add_argument("--local-actions-only", action="store_true", help="Write reminders only.")
    parser.add_argument("--db", type=Path, default=Path("billguard.db"))
    args = parser.parse_args()
    load_dotenv()

    async def run_cli() -> int:
        from src.supervisor import RunSupervisor

        run = RunSupervisor(db=args.db).start(
            args.eml_file or args.pdf_file, offline_extraction=args.no_llm_fallback,
            local_actions_only=args.local_actions_only,
        )
        return await run.task

    try:
        status = asyncio.run(run_cli())
    except KeyboardInterrupt:
        status = 130
    if status:
        raise SystemExit(status)

if __name__ == "__main__":
    main()
