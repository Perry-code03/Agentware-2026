"""Read-only reviews for statements, renewal offers, and call transcripts."""

import re
from decimal import Decimal

from src.firewall import has_malicious_content, sanitize_bill_text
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
    if email.vision_path and not has_malicious_content(warnings):
        from src.local_extraction import scan_with_status
        from src.policy import PolicyViolation

        agent._state("LOCAL_OCR")
        transcription, detail = scan_with_status(email.vision_path)
        agent._event("LOCAL_OCR", detail)
        if not transcription:
            try:
                agent.policy.check_action("upload_cloud_vision")
            except PolicyViolation as error:
                reason = error.decision.rule_triggered
                agent.hold_document(email, "Scan review", "Local OCR could not read this scan. "
                                    "Cloud upload is disabled. Review the original locally.", reason, stage=reason)
                return None, warnings
            if agent.offline_extraction:
                agent.hold_document(email, "Scan review", "Local OCR could not read this scan and Gemini "
                                    "is unavailable. Review the original locally.", "VISION_SKIPPED")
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
    malicious = has_malicious_content(warnings)
    agent._event("FIREWALL_SCAN", f"{len(warnings)} warning(s)", security_warnings=warnings,
                policy_verdict="BLOCK" if malicious else "REDACTED" if warnings else None,
                **({"rule_triggered": "MALICIOUS_BILL_CONTENT"} if malicious else {}))
    return clean, warnings
