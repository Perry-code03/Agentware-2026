"""Run BillGuard's unattended pipeline from Gmail or a local bill."""

import argparse
import asyncio
import imaplib
from pathlib import Path

from dotenv import load_dotenv

from src.actions import vendor_contacts
from src.audit import Trace
from src.bill_actions import finish_bill
from src.extraction import GeminiError, GeminiExtractor, extract_local, gemini_key
from src.firewall import sanitize_bill_text
from src.invoice_response import UnusableBill
from src.ledger import Ledger
from src.policy import MAX_EMAILS_PER_RUN, PolicyEngine, PolicyViolation
from src.pricing import find_cheaper_plans
from src.schemas import RawEmail
from src.watcher import IMAPFailure, fetch_unread_bills_imap, load_local_file, looks_like_bill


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
        self.report_events: list[dict] = []
        self.policy = PolicyEngine(self.contacts)
        self.extractor = GeminiExtractor(self.policy, self._log_extraction_policy)

    def _start_trace(self) -> None:
        self.audit = Trace(self.trace_dir, self.requested_run_id)
        self.run_id = self.audit.run_id
        self.trace = self.audit.path

    def _event(self, state: str, detail: str = "", **fields) -> None:
        entry = self.audit.append(state, detail, tokens_used=self.extractor.tokens,
                                  cost_usd=float(self.extractor.cost), **fields)
        self.report_events.append(entry)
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
            for index, email in enumerate(emails[:MAX_EMAILS_PER_RUN]):
                self._state("DEDUPLICATE")
                if self.ledger.is_processed(email.message_id):
                    self._event("DEDUPLICATE", "Message already recorded")
                    continue
                count += self._process(email, index, mailbox=path is None)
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
            self._event("FAILED", str(error) if isinstance(error, (GeminiError, IMAPFailure, ValueError)) else type(error).__name__)
            raise

    def _process(self, email: RawEmail, count: int, *, mailbox: bool) -> bool:
        self.report_events.clear()
        self._state("FIREWALL_SCAN")
        clean, warnings = sanitize_bill_text(email.body, is_html=email.is_html)
        if email.vision_path:
            if self.offline_extraction:
                self._event("VISION_SKIPPED", "Gemini vision is required for this image or scanned PDF. "
                            "Enable LLM_API_KEY or provide a text-based bill.")
                return False
            self._state("VISION_TRANSCRIBE")
            transcription = self.extractor.transcribe(email.vision_path, count)
            self._check_kill()
            scanned, scan_warnings = sanitize_bill_text(transcription)
            clean += "\n" + scanned
            warnings.extend(scan_warnings)
        if email.attachment_text:
            attachment, attachment_warnings = sanitize_bill_text(email.attachment_text, is_html=False)
            clean += "\n" + attachment
            warnings.extend(attachment_warnings)
        self._event("FIREWALL_SCAN", f"{len(warnings)} warning(s)", security_warnings=warnings,
                    policy_verdict="REDACTED" if warnings else None)

        if mailbox and not looks_like_bill(email, clean):
            return self._skip_non_bill(email, "No bill keywords or PDF attachment")
        self._state("EXTRACT_BILL_JSON")
        try:
            bill, model = self._extract(clean, count)
        except ValueError as error:
            if not mailbox:
                raise
            return self._skip_non_bill(email, str(error))
        self._event("EXTRACT_BILL_JSON", f"Validated bill record with {model}")
        self._state("LEDGER_ANOMALY_CHECK")
        flags = self.ledger.record_bill(email, bill)
        if flags is None:
            self._event("LEDGER_ANOMALY_CHECK", "Message recorded by another run")
            return False
        burn = self.ledger.burn_rate()
        if burn.get("INR", {}).get("monthly", 0) > self.ledger.preferences.rules().monthly_budget_cap:
            flags.append("MONTHLY_BUDGET_EXCEEDED")
        unknown = not self.local_actions_only and bill.vendor.strip().casefold() not in self.contacts
        if unknown:
            self.ledger.preferences.hold(self.run_id, email.message_id, bill.vendor, "unknown_vendor",
                                         f"Review {bill.currency} {bill.amount:,.2f} from an unknown vendor")
        self._event("LEDGER_ANOMALY_CHECK", ", ".join(flags) or "No anomalies",
                    bill={"vendor": bill.vendor, "plan": bill.plan_name, "currency": bill.currency,
                          "amount": bill.amount, "cycle": bill.billing_cycle, "flags": flags},
                    burn=burn, policy_verdict="BLOCK" if unknown else None,
                    rule_triggered="UNKNOWN_VENDOR_REVIEW" if unknown else None)

        finish_bill(self, bill, flags, email.message_id, count, find_cheaper_plans)
        return True

    def _skip_non_bill(self, email: RawEmail, detail: str) -> bool:
        self._check_kill()
        self.ledger.mark_ignored(email.message_id)
        self._event("SKIPPED_NON_BILL", detail)
        return False

    def _extract(self, clean: str, count: int):
        if self.offline_extraction:
            return extract_local(clean), "local parser"
        try:
            return self.extractor.extract(clean, count), self.extractor.model
        except UnusableBill as error:
            try:
                return extract_local(clean), "local parser fallback"
            except ValueError:
                raise error from None

    def _try_delivery(self, deliver, *args, **kwargs) -> bool:
        try:
            return deliver(*args, **kwargs)
        except (imaplib.IMAP4.error, OSError, RuntimeError, ValueError) as error:
            self._event("EXECUTE_ACTIONS", f"{deliver.__name__} failed",
                        error_type=type(error).__name__)
            return False

def main() -> None:
    parser = argparse.ArgumentParser(description="Run one BillGuard watch cycle.")
    files = parser.add_mutually_exclusive_group()
    files.add_argument("--eml-file", type=Path)
    files.add_argument("--pdf-file", type=Path)
    files.add_argument("--bill-file", type=Path)
    parser.add_argument("--no-llm-fallback", action="store_true", help="Extract locally without Gemini.")
    parser.add_argument("--local-actions-only", action="store_true", help="Write reminders only.")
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
    except KeyboardInterrupt:
        status = 130
    if status:
        raise SystemExit(status)

if __name__ == "__main__":
    main()
