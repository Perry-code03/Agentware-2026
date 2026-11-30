"""Deterministic CSV bank/billing statement auditor for malformed exports."""

import csv
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation


@dataclass
class StatementAudit:
    valid_rows: list[dict] = field(default_factory=list)
    row_errors: list[dict] = field(default_factory=list)
    stated_total: Decimal | None = None
    computed_total: Decimal = Decimal("0.00")
    total_mismatch: bool = False
    flags: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [
            f"Parsed {len(self.valid_rows)} valid row(s), flagged {len(self.row_errors)} broken/anomalous row(s).",
            f"Recomputed total: {self.computed_total:.2f}",
        ]
        if self.stated_total is not None:
            parts.append(f"Stated total: {self.stated_total:.2f}")
        if self.total_mismatch:
            parts.append("WARNING: Stated total does NOT match sum of valid rows.")
        return " ".join(parts)


def _parse_iso_date(raw: str) -> tuple[date | None, str | None]:
    parts = raw.strip().split("-")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return None, f"Invalid date format '{raw}'"
    try:
        return date(int(parts[0]), int(parts[1]), int(parts[2])), None
    except ValueError as error:
        return None, f"Impossible date '{raw}' ({error})"


def audit_csv_statement(text: str) -> StatementAudit:
    """Audit a CSV statement row-by-row without crashing on broken rows."""
    result = StatementAudit()
    lines = [(number, line) for number, line in enumerate(text.splitlines(), 1) if line.strip()]
    if not lines:
        result.flags.append("EMPTY_STATEMENT")
        return result

    header = [column.strip().casefold() for column in next(csv.reader([lines[0][1]]))]
    amount_key = next((key for key in header if "amount" in key), None)
    if not {"txn_id", "date"}.issubset(header) or not amount_key or len(header) != len(set(header)):
        result.flags.append("UNRECOGNIZED_STATEMENT_COLUMNS")
        result.row_errors.append({"line": lines[0][0], "reason": "Expected unique txn_id, date and amount columns"})
        return result
    expected_cols = len(header)
    id_column, amount_column = header.index("txn_id"), header.index(amount_key)
    seen_ids: dict[str, int] = {}

    for line_no, raw_line in lines[1:]:
        if raw_line.count('"') % 2 != 0:
            result.row_errors.append({"line": line_no, "reason": "Unbalanced quote", "raw": raw_line[:120]})
            continue

        if "," not in raw_line and ";" in raw_line:
            result.row_errors.append({"line": line_no, "reason": "Mixed delimiter (semicolon instead of comma)", "raw": raw_line[:120]})
            continue

        try:
            row = next(csv.reader([raw_line]))
        except csv.Error as error:
            result.row_errors.append({"line": line_no, "reason": f"CSV parse error: {error}", "raw": raw_line[:120]})
            continue

        compact_total = len(row) == 2 and row[0].strip().upper() == "TOTAL"
        total_row = len(row) > id_column and row[id_column].strip().upper() == "TOTAL"
        if total_row or compact_total:
            try:
                cell = row[1] if compact_total else row[amount_column]
                amount = Decimal(cell.strip())
                if not amount.is_finite():
                    raise InvalidOperation
                amount = amount.quantize(Decimal("0.01"))
                if result.stated_total is None:
                    result.stated_total = amount
                elif amount != result.stated_total:
                    result.row_errors.append({"line": line_no, "reason": "Conflicting statement totals"})
            except (IndexError, InvalidOperation):
                result.row_errors.append({"line": line_no, "reason": "Unparseable TOTAL row"})
            continue

        if len(row) != expected_cols:
            maybe_id = row[id_column].strip() if len(row) > id_column else ""
            if maybe_id:
                seen_ids.setdefault(maybe_id, line_no)
            result.row_errors.append({
                "line": line_no,
                "txn_id": maybe_id,
                "reason": f"Column count mismatch (expected {expected_cols}, got {len(row)})",
                "raw": raw_line[:120],
            })
            continue

        record = dict(zip(header, row))
        txn_id = record.get("txn_id", "").strip()
        raw_date = record.get("date", "").strip()
        raw_amount = record.get(amount_key, "").strip()

        errors_for_row: list[str] = []
        if txn_id:
            if txn_id in seen_ids:
                errors_for_row.append(f"Duplicate transaction ID '{txn_id}' (first seen on line {seen_ids[txn_id]})")
            else:
                seen_ids[txn_id] = line_no

        if not txn_id:
            errors_for_row.append("Missing transaction ID")
        _, date_err = _parse_iso_date(raw_date)
        if date_err:
            errors_for_row.append(date_err)

        parsed_amount: Decimal | None = None
        try:
            amount = Decimal(raw_amount)
            if not amount.is_finite():
                raise InvalidOperation
            parsed_amount = amount.quantize(Decimal("0.01"))
        except InvalidOperation:
            errors_for_row.append(f"Invalid amount '{raw_amount}'")

        if errors_for_row:
            result.row_errors.append({
                "line": line_no,
                "txn_id": txn_id,
                "reason": "; ".join(errors_for_row),
                "raw": raw_line[:120],
            })
            continue

        result.valid_rows.append(record)
        if parsed_amount is not None:
            result.computed_total += parsed_amount

    if result.row_errors:
        result.flags.append("BROKEN_STATEMENT_ROWS")
    if result.stated_total is not None and result.stated_total != result.computed_total:
        result.total_mismatch = True
        result.flags.append("STATEMENT_TOTAL_MISMATCH")

    return result
