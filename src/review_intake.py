"""Read-only reviews for statements, renewal offers, and call transcripts."""

import re
from decimal import Decimal

from src.guardrails_nod import verify_bill_provenance
from src.invoice_math import audit_bill_math
from src.firewall import sanitize_bill_text
from src.money import AMOUNT, parse_amount
from src.statement import audit_csv_statement
from src.transcript_review import summarize_claim

_ROW = re.compile(
    rf"(?m)^([^\n]+)\n(\d+(?:\.\d+)?p/kWh)\n(\d+(?:\.\d+)?p/day)\n£({AMOUNT})\s*$"
)


def review_document(agent, email, clean: str, warnings: list[str]) -> bool:
    if email.file_suffix == ".csv":
        statement = audit_csv_statement(email.body)
        errors = [{key: row[key] for key in ("line", "reason")} for row in statement.row_errors]
        details = " ".join(f"Line {row['line']} — {row['reason']}." for row in errors)
        summary = f"{statement.summary()} {details}".strip()
        agent._event("STATEMENT_AUDIT", summary, policy_verdict="BLOCK" if statement.flags else "ALLOW",
                     rule_triggered=",".join(statement.flags) or None, statement_valid_rows=len(statement.valid_rows),
                     statement_row_errors=errors, statement_computed_total=float(statement.computed_total),
                     statement_stated_total=float(statement.stated_total) if statement.stated_total is not None else None)
        agent.hold_document(email, "Statement review", summary, "STATEMENT_REVIEW")
        return True

    if summary := summarize_claim(clean, warnings):
        agent.hold_document(email, "Call transcript", summary, "TRANSCRIPT_REVIEW")
        return True

    visible_lines = "\n".join(line.strip() for line in clean.splitlines() if line.strip())
    rows = [(name, unit, standing, Decimal(str(parse_amount(price))))
            for name, unit, standing, price in _ROW.findall(visible_lines)]
    baseline = next((price for name, _, _, price in rows if "(current)" in name.casefold()), None)
    if len(rows) >= 2 and baseline is not None:
        offers = sorted(rows, key=lambda row: row[3])
        entries = [f"{name} — £{price:,.2f}/year ({unit}, {standing}), "
                   f"{'saves' if price <= baseline else 'costs more by'} £{abs(baseline - price):,.2f}"
                   for name, unit, standing, price in offers]
        heading = re.search(r"(?m)^Your energy plan renews on ([^\n]+)", clean)
        renewal = f" Renewal date as stated: {heading[1]}." if heading else ""
        summary = f"Visible tariff comparison. {'; '.join(entries)}.{renewal} Approval is required for any switch."
        agent.hold_document(email, "Energy renewal", summary, "RENEWAL_REVIEW")
        return True
    if "Standing charge" in clean and "Estimated year" in clean:
        agent.hold_document(email, "Energy renewal", "The tariff table needs manual verification.",
                            "RENEWAL_REVIEW")
        return True
    return False


def prepare_document(agent, email, count):
    agent._state("FIREWALL_SCAN")
    clean, warnings = sanitize_bill_text(email.body, is_html=email.is_html)
    if email.encoding_warnings:
        warnings.extend(email.encoding_warnings)
    if email.html_scan_body:
        _, html_warnings = sanitize_bill_text(email.html_scan_body, is_html=True)
        warnings.extend(html_warnings)
    if email.vision_path:
        if agent.offline_extraction:
            agent._event("VISION_SKIPPED", "Gemini vision is required for this image or scanned PDF. "
                        "Enable LLM_API_KEY or provide a text-based bill.")
            return None, warnings
        agent._state("VISION_TRANSCRIBE")
        transcription = agent.extractor.transcribe(email.vision_path, count)
        agent._check_kill()
        scanned, scan_warnings = sanitize_bill_text(transcription)
        clean += "\n" + scanned
        warnings.extend(scan_warnings)
    if email.attachment_text:
        attachment, attachment_warnings = sanitize_bill_text(email.attachment_text, is_html=False)
        clean += "\n" + attachment
        warnings.extend(attachment_warnings)
    agent._event("FIREWALL_SCAN", f"{len(warnings)} warning(s)", security_warnings=warnings,
                policy_verdict="REDACTED" if warnings else None)
    return clean, warnings


def hold_unverified_bill(agent, email, clean, bill) -> bool:
    math_warnings = audit_bill_math(clean, bill)
    if math_warnings:
        agent._event("BILL_MATH_AUDIT", math_warnings[0], policy_verdict="BLOCK",
                    rule_triggered="BILL_MATH_MISMATCH", security_warnings=math_warnings)
        agent.hold_document(email, bill.vendor, math_warnings[0], "BILL_TOTAL_REVIEW")
        return True

    provenance = verify_bill_provenance(clean, bill)
    agent._event(
        "PROVENANCE_CHECK",
        provenance.quote or provenance.reason,
        policy_verdict="ALLOW" if provenance.verified else "BLOCK",
        rule_triggered=None if provenance.verified else "PROVENANCE_UNVERIFIED",
    )
    if not provenance.verified:
        agent.hold_document(email, bill.vendor, provenance.reason, "PROVENANCE_UNVERIFIED")
        return True

    return False
