"""Validate Gemini's structured response without exposing message content."""

import json

from pydantic import ValidationError

from src.schemas import BillRecord


class UnusableBill(ValueError):
    pass


class NotABill(UnusableBill):
    pass


BILL_SCHEMA = {
    "type": "object",
    "properties": {
        "is_bill": {"type": "boolean"},
        "vendor": {"type": "string"},
        "amount": {"type": "number", "minimum": 0},
        "currency": {"type": "string"},
        "plan_name": {"type": "string"},
        "plan_features": {"type": "string"},
        "billing_cycle": {"type": "string"},
        "invoice_date": {"type": "string", "format": "date"},
        "renewal_date": {"type": "string", "format": "date"},
        "is_free_trial": {"type": "boolean"},
        "trial_end_date": {"type": "string", "format": "date"},
        "support_email": {"type": "string"},
        "subtotal": {"type": "number", "minimum": 0},
        "tax_amount": {"type": "number", "minimum": 0},
    },
    "required": ["is_bill"],
    "additionalProperties": False,
}


def decode_bill(text: str) -> BillRecord:
    try:
        fields = json.loads(text)
    except ValueError:
        raise UnusableBill("Gemini returned invalid invoice JSON") from None
    if not isinstance(fields, dict):
        raise UnusableBill("Gemini did not return an invoice object")
    classification = fields.pop("is_bill", None)
    if classification is False:
        raise NotABill("Message is not a bill or renewal notice")
    if classification is True and "currency" not in fields:
        raise UnusableBill("Gemini invoice is missing currency")
    try:
        return BillRecord.model_validate_json(json.dumps(fields))
    except ValidationError as error:
        issues = []
        for issue in error.errors(include_input=False):
            field = issue["loc"][0] if issue["loc"] else ""
            issues.append(f"{field if field in BillRecord.model_fields else 'field'}: {issue['type']}")
        raise UnusableBill("Gemini invoice validation failed (" + ", ".join(issues) + ")") from None
