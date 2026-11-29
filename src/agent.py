"""Run BillGuard's unattended pipeline from Gmail or a local bill."""

import imaplib
from pathlib import Path

from src.actions import vendor_contacts
from src.audit import Trace
from src.bill_actions import finish_bill
from src.extraction import GeminiError, GeminiExtractor, extract_for_intake, gemini_key
from src.mock_gmail import mark_seen
from src.currency_fx import normalized_monthly_burn
from src.utility_intel import is_metered_utility
from src.ledger import Ledger
from src.policy import MAX_EMAILS_PER_RUN, PolicyEngine, PolicyViolation
from src.pricing import find_cheaper_plans, reference_plans
from src.schemas import RawEmail
from src.review_intake import hold_unverified_bill, prepare_document, review_document
from src.stop import stopped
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
        if stopped(self.kill_flag):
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
            if emails and emails[0].mock_mailbox:
                self._event("INGEST", "Read queued messages from the SQLite mock mailbox",
                            input_count=len(emails), adapter="mock_gmail")
            count = 0
            for index, email in enumerate(emails[:MAX_EMAILS_PER_RUN]):
                self._state("DEDUPLICATE")
                if self.ledger.is_processed(email.message_id):
                    self._event("DEDUPLICATE", "Message already recorded")
                    continue
                try:
                    count += self._process(email, index, mailbox=path is None)
                except (ValueError, OSError, RuntimeError) as error:
                    if path or isinstance(error, (RunStopped, PolicyViolation)):
                        raise
                    if self.ledger.jobs.pending(email.message_id) or not isinstance(error, ValueError):
                        self._event("INPUT_RETRY", "A bill needs retry after an interrupted step")
                    else:
                        self.hold_document(email, "Unrecognized email", "Review this unread item or mark it read.",
                                           "INPUT_REVIEW")
                if email.mock_mailbox and self.ledger.is_processed(email.message_id):
                    self._check_kill()
                    mark_seen(email.message_id, email.mock_mailbox)
            self._check_kill()
            self._event("COMPLETE", f"{count} bill(s) processed", task_receipt={
                "bills_processed": count, "tokens_used": self.extractor.tokens,
                "cost_usd": float(self.extractor.cost), "max_auto_spend": 0, "outbound_mode": "DRAFT_ONLY",
            })
            return count
        except (RunStopped, KeyboardInterrupt):
            self._event("KILLED", "Run stopped", policy_verdict="KILLED", event="KILLED_BY_USER")
            return 0
        except PolicyViolation as error:
            self._event("POLICY_CHECK", "Run blocked", policy_verdict="BLOCK",
                        rule_triggered=error.decision.rule_triggered)
            raise
        except Exception as error:
            detail = str(error) if isinstance(error, (GeminiError, IMAPFailure, ValueError)) else type(error).__name__
            self._event("FAILED", detail, retryable=isinstance(error, (OSError, RuntimeError)))
            raise

    def _process(self, email: RawEmail, count: int, *, mailbox: bool) -> bool:
        self.report_events.clear()
        if saved := self.ledger.jobs.pending(email.message_id):
            self._event("RESUME_BILL", "Restored validated bill and pending actions")
            bill, flags = saved
            return self._finish(email, bill, flags, count)
        if email.ingest_error:
            self.hold_document(email, "Unreadable message attachment", email.ingest_error, "INPUT_REVIEW")
            return True
        clean, warnings = prepare_document(self, email, count)
        if clean is None:
            return False
        if review_document(self, email, clean, warnings):
            return True

        if mailbox and not looks_like_bill(email, clean):
            return self._skip_non_bill(email, "No bill keywords or PDF attachment")
        self._state("EXTRACT_BILL_JSON")
        try:
            bill, model = extract_for_intake(self.extractor, clean, count,
                                            offline=self.offline_extraction or bool(email.mock_mailbox))
        except ValueError as error:
            if not mailbox:
                raise
            return self._skip_non_bill(email, str(error))
        self._event("EXTRACT_BILL_JSON", f"Validated bill record with {model}")

        if hold_unverified_bill(self, email, clean, bill):
            return True

        self._state("LEDGER_ANOMALY_CHECK")
        flags = self.ledger.record_bill(email, bill, defer_completion=True)
        if flags is None:
            self._event("LEDGER_ANOMALY_CHECK", "Message recorded by another run")
            return False
        return self._finish(email, bill, flags, count)

    def hold_document(self, email, vendor, summary, reason):
        self._check_kill()
        self.ledger.preferences.hold(self.run_id, email.message_id, vendor, "review_bill", summary)
        self.ledger.record_disposition(email)
        self._event("DOCUMENT_REVIEW", summary, policy_verdict="BLOCK", rule_triggered=reason)

    def _finish(self, email, bill, flags, count):
        burn = self.ledger.burn_rate()
        budget_cap = self.ledger.preferences.rules().monthly_budget_cap
        norm_burn = normalized_monthly_burn(burn)
        if norm_burn["monthly_total"] > budget_cap:
            flags.append("MONTHLY_BUDGET_EXCEEDED")
        if "PRICE_HIKE" in flags and is_metered_utility(bill.vendor, bill.plan_name):
            flags = ["USAGE_SPIKE" if f == "PRICE_HIKE" else f for f in flags]
        unknown = not self.local_actions_only and bill.vendor.strip().casefold() not in self.contacts
        if unknown:
            self.ledger.preferences.hold(self.run_id, email.message_id, bill.vendor, "unknown_vendor",
                                         f"Review {bill.currency} {bill.amount:,.2f} from an unknown vendor")
        self._event("LEDGER_ANOMALY_CHECK", ", ".join(flags) or "No anomalies",
                    bill={"vendor": bill.vendor, "plan": bill.plan_name, "currency": bill.currency,
                          "amount": bill.amount, "cycle": bill.billing_cycle, "flags": flags},
                    burn=burn, policy_verdict="BLOCK" if unknown else None,
                    rule_triggered="UNKNOWN_VENDOR_REVIEW" if unknown else None)

        search = reference_plans if email.mock_mailbox else find_cheaper_plans
        finish_bill(self, bill, flags, email.message_id, count, search, sandbox=bool(email.mock_mailbox))
        self._check_kill()
        self.ledger.jobs.complete(email.message_id)
        return True

    def _skip_non_bill(self, email: RawEmail, detail: str) -> bool:
        self._check_kill()
        self.ledger.record_disposition(email, redact_metadata=True)
        self._event("SKIPPED_NON_BILL", detail)
        return False

    def _try_delivery(self, deliver, *args, **kwargs) -> bool:
        try:
            return deliver(*args, **kwargs)
        except (imaplib.IMAP4.error, OSError, RuntimeError, ValueError) as error:
            self._event("EXECUTE_ACTIONS", f"{deliver.__name__} failed",
                        error_type=type(error).__name__)
            return False


if __name__ == "__main__":
    from src.cli import main

    main()
