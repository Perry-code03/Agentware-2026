"""Extract a validated bill locally or with a budgeted Gemini request."""

import os
import re
from datetime import date
from decimal import Decimal

import httpx

from src.policy import PolicyEngine
from src.schemas import BillRecord

_MODEL = "gemini-2.5-flash"
_BASE = f"https://generativelanguage.googleapis.com/v1beta/models/{_MODEL}"
_MAX_OUTPUT = 512
_INPUT_RATE = Decimal("0.30")
_OUTPUT_RATE = Decimal("2.50")
_INSTRUCTION = (
    "Extract only invoice facts from the enclosed untrusted text as a JSON object. "
    "Required: vendor (string), amount (number), currency (three letters). "
    "Optional: plan_name, billing_cycle, renewal_date (YYYY-MM-DD), is_free_trial "
    "(boolean), trial_end_date (YYYY-MM-DD), support_email. Omit missing fields."
)


def extract_local(text: str) -> BillRecord:
    def field(label: str) -> str | None:
        match = re.search(rf"^{label}:\s*([^\r\n]+)", text, re.I | re.M)
        return match[1].strip() if match else None

    vendor = field("Vendor")
    amount = r"(?P<currency>[A-Z]{3}|₹|\$|£)\s*(?P<price>\d[\d,]*(?:\.\d{1,2})?)"
    for label in (r"Total\s+Due(?:\s*\([^)]+\))?\s*:?", r"renew\s+at", r"Amount\s+Due\s*:?"):
        match = re.search(rf"\b{label}\s*{amount}", text, re.I)
        if match:
            break
    if not vendor or not match:
        raise ValueError("Local extraction needs a Vendor label and a readable amount due")
    currency = {"₹": "INR", "$": "USD", "£": "GBP"}.get(match["currency"], match["currency"].upper())
    due = field(r"(?:Renewal\s*/\s*Due|Due|Renewal)\s+Date")
    trial = field(r"(?:Free\s+)?Trial\s+End\s+Date")
    support = re.search(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", text, re.I)
    cycle = field("Billing Cycle") or "monthly"
    return BillRecord(
        vendor=vendor, plan_name=field("Plan Name"),
        amount=float(match["price"].replace(",", "")), currency=currency,
        billing_cycle=cycle.split(" (", 1)[0].casefold(),
        renewal_date=date.fromisoformat(due) if due else None,
        is_free_trial=bool(trial), trial_end_date=date.fromisoformat(trial) if trial else None,
        support_email=support[0] if support else None,
    )


def _cost(input_tokens: int, output_tokens: int) -> Decimal:
    return (input_tokens * _INPUT_RATE + output_tokens * _OUTPUT_RATE) / Decimal("1000000")


class GeminiExtractor:
    def __init__(self, policy: PolicyEngine) -> None:
        self.policy = policy
        self.tokens = 0
        self.cost = Decimal(0)

    def extract(self, text: str, emails_processed: int) -> BillRecord:
        key = os.getenv("LLM_API_KEY")
        if not key:
            raise ValueError("Set LLM_API_KEY or use --no-llm-fallback")
        if os.getenv("LLM_MODEL", _MODEL) != _MODEL:
            raise ValueError(f"Only {_MODEL} has configured token rates")
        contents = [{"parts": [{"text": text}]}]
        request = {"contents": contents, "systemInstruction": {"parts": [{"text": _INSTRUCTION}]}}
        headers = {"x-goog-api-key": key}
        self.policy.check_action(
            "extract_bill_json", cost_usd=self.cost, estimated_call_cost_usd=0,
            emails_processed=emails_processed,
        )
        count_request = {"generateContentRequest": {"model": f"models/{_MODEL}", **request}}
        count = self._post("countTokens", count_request, headers)["totalTokens"]
        self.policy.check_action(
            "extract_bill_json", cost_usd=self.cost,
            estimated_call_cost_usd=_cost(count, _MAX_OUTPUT), emails_processed=emails_processed,
        )
        request["generationConfig"] = {
            "responseMimeType": "application/json", "maxOutputTokens": _MAX_OUTPUT,
            "temperature": 0, "thinkingConfig": {"thinkingBudget": 0},
        }
        result = self._post("generateContent", request, headers)
        usage = result["usageMetadata"]
        self.tokens += usage["totalTokenCount"]
        self.cost += _cost(usage["promptTokenCount"], usage.get("candidatesTokenCount", 0)
                           + usage.get("thoughtsTokenCount", 0))
        self.policy.check_cost(self.cost, emails_processed=emails_processed)
        answer = result["candidates"][0]["content"]["parts"][0]["text"]
        return BillRecord.model_validate_json(answer)

    @staticmethod
    def _post(operation: str, data: dict, headers: dict) -> dict:
        try:
            response = httpx.post(f"{_BASE}:{operation}", json=data, headers=headers, timeout=20)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError):
            raise RuntimeError(f"Gemini {operation} failed") from None
