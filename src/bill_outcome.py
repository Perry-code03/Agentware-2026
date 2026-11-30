"""Persist one report for each evaluated bill, including early exits."""

from src.audit import import_error_detail, read_events
from src.egress import scrub_outbound_text
from src.extraction import GeminiError
from src.policy import PolicyViolation
from src.reports import build_report, report_json, save_report


class BillBlocked(Exception):
    def __init__(self, stage: str, reason: str):
        self.stage = stage
        self.reason = reason


def process_bill(agent, email, count, *, mailbox, repeated=False):
    agent.report_events.clear()
    agent.current_bill, agent.current_flags = None, []
    agent.active_bill = True
    agent.stage = "DEDUPLICATE"
    before_tokens, before_cost = agent.extractor.tokens, agent.extractor.cost
    try:
        try:
            if repeated:
                agent._event("DEDUPLICATE", bill_message_id=email.message_id)
                agent.current_flags = ["DUPLICATE_CHARGE"]
                agent._event("DEDUPLICATE", "Message already recorded", policy_verdict="BLOCK",
                             rule_triggered="DUPLICATE_MESSAGE")
            handled = agent._process(email, count, mailbox=mailbox)
        except (BillBlocked, PolicyViolation) as error:
            if isinstance(error, BillBlocked):
                stage, reason = error.stage, error.reason
            else:
                stage, reason = agent.stage, error.decision.rule_triggered
                agent.report_events.append({"state": stage, "policy_verdict": "BLOCK", "rule_triggered": reason})
            agent.ledger.record_disposition(email, redact_metadata=True)
            persist(agent, email, before_tokens, before_cost, "BLOCKED", stage, reason)
            agent._event("BILL_BLOCKED", reason, blocked_stage=stage, rule_triggered=reason)
            return True
        except (Exception, KeyboardInterrupt) as error:
            killed = agent.is_stopped(error)
            model_failure = isinstance(error, GeminiError)
            reason = type(error).__name__
            if killed:
                reason = "KILLED_BY_USER"
            elif isinstance(error, ImportError):
                reason = import_error_detail(error)
            elif isinstance(error, (OSError, RuntimeError, ValueError)):
                reason = scrub_outbound_text(str(error))[0] or reason
            persist(agent, email, before_tokens, before_cost, "BLOCKED" if killed else "FAILED",
                    agent.stage, reason, retryable=mailbox and model_failure and error.retryable)
            if mailbox and model_failure:
                agent._event("BILL_FAILED", reason, blocked_stage=agent.stage)
            raise
        if handled:
            persist(agent, email, before_tokens, before_cost, "COMPLETED")
        return handled
    finally:
        agent.active_bill = False


def persist(agent, email, before_tokens, before_cost, status, stage=None, reason=None, *, retryable=False):
    bill = agent.current_bill
    model = next((event["llm_model"] for event in reversed(agent.report_events) if event.get("llm_model")), None)
    tokens = agent.extractor.tokens - before_tokens
    unknown = bool(bill and not agent.policy.is_vendor_allowed(bill.vendor))
    report = build_report(
        bill, agent.current_flags, None, agent.report_events, agent.trace,
        status=status, blocked_stage=stage, blocked_reason=reason, llm_used=bool(model or tokens),
        llm_model=model or (agent.extractor.model if tokens else "None (Local Fallback)"),
        tokens_used=tokens, cost_usd=float(agent.extractor.cost - before_cost),
        retryable=retryable,
        is_unknown_vendor=unknown, note="Unknown vendor: not yet on your allowlist." if unknown else None,
    )
    save_report(agent.ledger.path, email.message_id, agent.run_id, report, complete=status != "FAILED")


def persist_interrupted_bill(db, trace, stage):
    """Recover an in-flight report after the supervisor hard-stops its worker."""
    import sqlite3
    from contextlib import closing

    from src.schemas import BillRecord

    current, offset = [], 0
    while batch := read_events(trace.path, offset):
        for offset, event in batch:
            if event.get("bill_message_id"):
                current = []
            current.append(event)
    if not current or not (identifier := current[0].get("bill_message_id")):
        return
    try:
        with closing(sqlite3.connect(db, timeout=.1)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM bill_reports WHERE message_id=? AND run_id=?",
                                  (identifier, trace.run_id)).fetchone():
                return
            row = connection.execute("SELECT bill_json,flags FROM bill_followups WHERE message_id=?",
                                     (identifier,)).fetchone()
            bill = BillRecord.model_validate_json(row[0]) if row else None
            flags = row[1].split(",") if row and row[1] else []
            model = next((event["llm_model"] for event in reversed(current) if event.get("llm_model")), None)
            unknown = bool(bill and not connection.execute("SELECT 1 FROM allowed_vendors WHERE vendor_name=?",
                                                           (bill.vendor.strip(),)).fetchone())
            report = build_report(
                bill, flags, None, current, trace.path, status="BLOCKED", blocked_stage=stage,
                blocked_reason="KILLED_BY_USER", llm_used=bool(model),
                llm_model=model or "None (Local Fallback)",
                tokens_used=current[-1]["tokens_used"] - current[0]["tokens_used"],
                cost_usd=current[-1]["cost_usd"] - current[0]["cost_usd"],
                is_unknown_vendor=unknown, note="Unknown vendor: not yet on your allowlist." if unknown else None,
            )
            connection.execute("INSERT OR IGNORE INTO processed_messages VALUES (?,?,?,?)",
                               (identifier, None, None, current[-1]["utc_ts"]))
            connection.execute("DELETE FROM bill_followups WHERE message_id=?", (identifier,))
            connection.execute("INSERT OR REPLACE INTO bill_reports VALUES (?,?,?)",
                               (identifier, trace.run_id, report_json(connection, identifier, report)))
    except (sqlite3.Error, ValueError):
        trace.append("REPORT_RECOVERY_FAILED", "Unable to persist the interrupted bill report")
