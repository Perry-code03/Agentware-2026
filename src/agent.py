"""Run BillGate's unattended pipeline from Gmail or a local bill."""

import imaplib
import re
from pathlib import Path

from src.audit import Trace, import_error_detail
from src.bill_actions import finish_bill
from src.bill_outcome import BillBlocked, process_bill
from src.egress import scrub_outbound_text
from src.extraction import GeminiError, GeminiExtractor, extract_local, gemini_key
from src.google_auth import GoogleSyncError, google_connected
from src.invoice_math import audit_bill_math
from src.invoice_response import UnusableBill
from src.ledger import Ledger
from src.policy import MAX_EMAILS_PER_RUN, PolicyEngine, PolicyViolation
from src.pricing import fallback_plans, find_cheaper_plans
from src.schemas import RawEmail
from src.review_intake import local_review, prepare_document
from src.stop import stopped
from src.telegram_report import notify_run
from src.mock_mail import sync_seen
from src.mock_scenarios import hike_reference
from src.watcher import IMAPFailure, load_local_file, looks_like_bill, mail_mode
from src.watcher import fetch_unread_mail as fetch_unread_bills_imap


class RunStopped(RuntimeError):
    pass


class BillGuard:
    def __init__(
        self, ledger: Ledger, *, offline_extraction: bool = False,
        local_actions_only: bool = False, trace_dir: Path = Path("traces"),
        reminder_dir: Path = Path("reminders"), kill_flag: Path = Path("kill.flag"),
        run_id: str | None = None, notify_webhook: bool = True, offline_pricing: bool = False,
        require_gemini: bool = False, notify_telegram: bool | None = None,
    ) -> None:
        self.ledger = ledger
        self.offline_extraction = offline_extraction or not gemini_key()
        self.require_gemini = require_gemini
        self.local_actions_only = local_actions_only
        self.notify_webhook = notify_webhook
        self.notify_telegram = notify_webhook if notify_telegram is None else notify_telegram
        self.offline_pricing = offline_pricing
        self.reminder_dir = reminder_dir
        self.kill_flag = kill_flag
        self.trace_dir = trace_dir
        self.requested_run_id = run_id
        self.contacts = {}
        self.active_bill = False
        self.report_events: list[dict] = []
        self.policy = PolicyEngine(vendor_lookup=ledger.is_vendor_allowed)
        self.extractor = GeminiExtractor(self.policy, self._log_extraction_policy, self._log_gemini_error)

    def _start_trace(self) -> None:
        self.audit = Trace(self.trace_dir, self.requested_run_id)
        self.run_id = self.audit.run_id
        self.trace = self.audit.path

    def _event(self, state: str, detail: str = "", **fields) -> None:
        if state in {"TOOL_PLAN", "TOOL_CALL", "TOOL_OBSERVE"}:
            self.stage = state
        entry = self.audit.append(state, detail, tokens_used=self.extractor.tokens,
                                  cost_usd=float(self.extractor.cost), **fields)
        self.report_events.append(entry)
        print(f"{state}: {detail}" if detail else state, flush=True)

        if self.active_bill and fields.get("policy_verdict") == "BLOCK":
            raise BillBlocked(state, fields.get("rule_triggered") or detail)

    def _log_extraction_policy(self, operation: str) -> None:
        self._check_kill()
        self._event("EXTRACT_BILL_JSON", operation, policy_verdict="ALLOW")

    def _log_gemini_error(self, error: GeminiError) -> None:
        if any(event.get("state") == "LLM_ERROR" and event.get("detail") == str(error)
               for event in self.report_events):
            return
        self._event("LLM_ERROR", str(error), error_status=error.status, error_reason=error.reason)

    def _check_kill(self) -> None:
        if stopped(self.kill_flag):
            raise RunStopped

    @staticmethod
    def is_stopped(error: BaseException) -> bool:
        return isinstance(error, (RunStopped, KeyboardInterrupt))

    def _state(self, name: str) -> None:
        self.stage = name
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
        self.extractor = GeminiExtractor(self.policy, self._log_extraction_policy, self._log_gemini_error)
        self._start_trace()
        try:
            self._state("INGEST")
            action = "load_local_file" if path else "fetch_unread_bills_imap"
            self._event("INGEST", action, policy_verdict=self.policy.check_action(action).verdict)
            self._check_kill()
            if path:
                emails = [load_local_file(path)]
            elif mail_mode() == "real":
                from src.google_sync import fetch_unread_bill_emails

                if not google_connected():
                    self._event("google_sync_skipped", "Connect Google before checking Gmail")
                emails = fetch_unread_bill_emails(is_processed=self.ledger.is_processed, kill_flag=self.kill_flag,
                                                  jobs=self.ledger.jobs)
            else:
                emails = fetch_unread_bills_imap(is_processed=self.ledger.is_processed)
            self._check_kill()
            count = 0
            for index, email in enumerate(emails[:MAX_EMAILS_PER_RUN]):
                if self.ledger.is_processed(email.message_id):
                    replay = email.model_copy(update={"message_id": f"duplicate:{self.run_id}:{index}"})
                    process_bill(self, replay, index, mailbox=path is None, repeated=True)
                    continue
                try:
                    count += process_bill(self, email, index, mailbox=path is None)
                except (ValueError, OSError, RuntimeError) as error:
                    if path or isinstance(error, (RunStopped, PolicyViolation)):
                        raise
                    if isinstance(error, GeminiError):
                        if error.retryable:
                            self._event("INPUT_RETRY", str(error))
                    elif self.ledger.jobs.pending(email.message_id) or not isinstance(error, ValueError):
                        self._event("INPUT_RETRY", "A bill needs retry after an interrupted step")
                    else:
                        self.hold_document(email, "Unrecognized email", "Review this unread item or mark it read.",
                                           "INPUT_REVIEW")
            self._check_kill()
            if path is None and emails and mail_mode() == "mock":
                sync_seen(self.ledger.is_processed)
            notify_run(self)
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
            safe_errors = (RuntimeError, OSError, GoogleSyncError, IMAPFailure, ValueError)
            detail = scrub_outbound_text(str(error))[0] if isinstance(error, safe_errors) else type(error).__name__
            if isinstance(error, ImportError):
                detail = import_error_detail(error)
            notify_run(self, failure={"state": "FAILED", "detail": detail, "blocked_stage": self.stage,
                                      "tokens_used": self.extractor.tokens, "cost_usd": float(self.extractor.cost)})
            self._event("FAILED", detail, blocked_stage=self.stage, retryable=isinstance(error, (OSError, RuntimeError)))
            raise

    def _process(self, email: RawEmail, count: int, *, mailbox: bool) -> bool:
        self._check_kill()
        self._event("DEDUPLICATE", bill_message_id=email.message_id)
        if saved := self.ledger.jobs.pending(email.message_id):
            self._event("RESUME_BILL", "Restored validated bill and pending actions")
            bill, flags = saved
            self.current_bill, self.current_flags = bill, flags
            if "DUPLICATE_CHARGE" in flags:
                self._event("DEDUPLICATE", "Duplicate charge", policy_verdict="BLOCK", rule_triggered="DUPLICATE_CHARGE")
            return self._finish(email, bill, flags, count)
        if email.ingest_error:
            self.hold_document(email, "Unreadable message attachment", email.ingest_error, "INPUT_REVIEW")
            return True
        clean, warnings = prepare_document(self, email, count)
        if clean is None:
            return False
        if review := local_review(self, email, clean, warnings):
            self.hold_document(email, *review)
            return True

        if mailbox and not looks_like_bill(email, clean):
            return self._skip_non_bill(email, "No bill keywords or PDF attachment")
        self._state("EXTRACT_BILL_JSON")
        try:
            bill, model = self._extract(clean, count)
        except ValueError as error:
            if not mailbox:
                raise
            return self._skip_non_bill(email, str(error))
        self.current_bill = bill
        self._event("EXTRACT_BILL_JSON", f"Validated bill record with {model}",
                    llm_model=model if model not in {"local parser", "local parser fallback"} else None)

        math_warnings = audit_bill_math(clean, bill)
        if math_warnings:
            self.hold_document(email, bill.vendor, math_warnings[0], "BILL_MATH_MISMATCH",
                               stage="BILL_MATH_AUDIT", warnings=math_warnings)
            return True

        self._state("LEDGER_ANOMALY_CHECK")
        invoice = re.search(r"(?im)^invoice\s*(?:no\.?|number|#)\s*[:#]?\s*([\w/-]+)\s*$", clean)
        flags = self.ledger.record_bill(email, bill, defer_completion=True, block_duplicates=True,
                                        invoice_ref=invoice[1] if invoice else None,
                                        mock_reference=hike_reference(email.message_id, bill)
                                        if mailbox and mail_mode() == "mock" else None)
        if flags is None:
            self._event("DEDUPLICATE", "Message recorded by another run", policy_verdict="BLOCK",
                        rule_triggered="DUPLICATE_MESSAGE")
        self.current_flags = flags
        if "DUPLICATE_CHARGE" in flags:
            self._event("DEDUPLICATE", "Duplicate charge", policy_verdict="BLOCK", rule_triggered="DUPLICATE_CHARGE")
        return self._finish(email, bill, flags, count)

    def hold_document(self, email, vendor, summary, reason, *, stage="DOCUMENT_REVIEW", warnings=None):
        self._check_kill()
        self.ledger.preferences.hold(self.run_id, email.message_id, vendor, "review_bill", summary)
        self.ledger.record_disposition(email)
        if stage == "BILL_MATH_AUDIT":
            self._event("DOCUMENT_REVIEW", summary, rule_triggered="BILL_TOTAL_REVIEW")
        self._event(stage, summary, policy_verdict="BLOCK", rule_triggered=reason, security_warnings=warnings)

    def _finish(self, email, bill, flags, count):
        burn = self.ledger.burn_rate()
        rules = self.ledger.preferences.rules()
        if bill.currency == rules.currency and burn.get(rules.currency, {}).get("monthly", 0) > rules.monthly_budget_cap:
            flags.append("MONTHLY_BUDGET_EXCEEDED")
        vendor = bill.vendor.strip().casefold()
        self.contacts = {vendor: self.ledger.vendor_support_email(bill.vendor)}
        unknown = not self.policy.is_vendor_allowed(bill.vendor)
        if unknown and not self.local_actions_only:
            self.ledger.preferences.hold(self.run_id, email.message_id, bill.vendor, "unknown_vendor",
                                         f"Review {bill.currency} {bill.amount:,.2f} from an unknown vendor")
        self._event("LEDGER_ANOMALY_CHECK", ", ".join(flags) or "No anomalies",
                    bill={"vendor": bill.vendor, "plan": bill.plan_name, "currency": bill.currency,
                          "amount": bill.amount, "cycle": bill.billing_cycle, "flags": flags},
                    burn=burn, policy_verdict="DRAFT_ONLY" if unknown else None,
                    rule_triggered="UNKNOWN_VENDOR_REVIEW" if unknown else None)

        search = fallback_plans if self.offline_pricing else find_cheaper_plans
        finish_bill(self, bill, flags, email.message_id, count, search)
        self._check_kill()
        return True

    def _skip_non_bill(self, email: RawEmail, detail: str) -> bool:
        self._check_kill()
        self.ledger.record_disposition(email, redact_metadata=True, clear_retry=True)
        self._event("SKIPPED_NON_BILL", detail)
        return False

    def _extract(self, clean: str, count: int):
        if self.offline_extraction:
            return extract_local(clean), "local parser"
        try:
            return self.extractor.extract(clean, count), self.extractor.model
        except (GeminiError, UnusableBill) as error:
            if isinstance(error, GeminiError):
                self._log_gemini_error(error)
            if self.require_gemini:
                raise
            try:
                return extract_local(clean), "local parser fallback"
            except ValueError:
                raise error from None

    def _try_delivery(self, deliver, *args, **kwargs) -> bool:
        try:
            return deliver(*args, **kwargs)
        except (PolicyViolation, RunStopped):
            raise
        except (imaplib.IMAP4.error, OSError, RuntimeError, ValueError) as error:
            self._event("EXECUTE_ACTIONS", f"{deliver.__name__} failed",
                        error_type=type(error).__name__)
            return False



if __name__ == "__main__":
    from src.cli import main

    main()
