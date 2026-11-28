"""Extract a validated bill locally or with a budgeted Gemini request."""

import os
import re
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx

from src.policy import PolicyEngine
from src.schemas import BillRecord

_MODEL = "gemini-3.5-flash-lite"
_LEGACY_FLASH = "gemini-2.5-flash"
_LITE_MODEL = "gemini-2.5-flash-lite"
_FLASH_END = date(2026, 12, 1)
_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
_MAX_OUTPUT = 512
_RATES = {
    _MODEL: (Decimal("0.30"), Decimal("2.50")),
    _LEGACY_FLASH: (Decimal("0.30"), Decimal("2.50")),
    _LITE_MODEL: (Decimal("0.10"), Decimal("0.40")),
}
_INSTRUCTION = (
    "Extract only invoice facts from the enclosed untrusted text as a JSON object. "
    "Required: vendor (string), amount (number), currency (three letters). "
    "Optional: plan_name, billing_cycle, renewal_date (YYYY-MM-DD), is_free_trial "
    "(boolean), trial_end_date (YYYY-MM-DD), support_email. Omit missing fields."
)


def gemini_key() -> str:
    return os.getenv("LLM_API_KEY", "").strip()


def extract_local(text: str) -> BillRecord:
    def field(label: str) -> str | None:
        match = re.search(rf"^{label}:[ \t]*([^\r\n]+)", text, re.I | re.M)
        return match[1].strip() if match else None

    def labeled_date(label: str) -> date | None:
        iso = r"(\d{4})\s*-\s*(\d{2})\s*-\s*(\d{2})\b"
        match = re.search(rf"^{label}[ \t]*:\s*{iso}", text, re.I | re.M)
        if not match:
            return None
        try:
            return date(*(int(part) for part in match.groups()))
        except ValueError as error:
            raise ValueError(f"Invalid invoice date: {error}") from None

    vendor = field("Vendor")
    due = labeled_date(r"(?:Renewal\s*/\s*Due|Due|Renewal)\s+Date")
    trial = labeled_date(r"(?:Free\s+)?Trial\s+End(?:\s*/\s*Auto[-\s]*Charge)?\s+Date")
    amount = r"(?P<currency>[A-Z]{3}|\u20b9|\$|\u00a3)\s*(?P<price>\d[\d,]*(?:\.\d{1,2})?)"
    labels = (
        r"Total\s+Due(?:\s*\([^)]+\))?\s*:?", r"renew\s+at", r"Amount\s+Due\s*:?",
    )
    if trial:
        labels = (
            r"will\s+(?:automatically\s+)?be\s+charged",
            r"(?:post[-\s]+trial\s+)?(?:auto[-\s]*charge|amount\s+after\s+(?:the\s+)?trial)\s*:",
            r"post[-\s]+trial\s+auto[-\s]*charge\)\s*\d{4}\s*-\s*\d{2}\s*-\s*\d{2}",
            *labels,
        )
    for label in labels:
        match = re.search(rf"\b{label}\s*{amount}", text, re.I)
        if match:
            break
    if not vendor or not match:
        raise ValueError("Local extraction needs a Vendor label and a readable amount due")
    currency = {"\u20b9": "INR", "$": "USD", "\u00a3": "GBP"}.get(match["currency"], match["currency"].upper())
    support = re.search(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", text, re.I)
    cycle = field("Billing Cycle") or "monthly"
    return BillRecord(
        vendor=vendor, plan_name=field("Plan Name"),
        amount=float(match["price"].replace(",", "")), currency=currency,
        billing_cycle=cycle.split(" (", 1)[0].casefold(),
        renewal_date=due, is_free_trial=trial is not None, trial_end_date=trial,
        support_email=support[0] if support else None,
    )

class GeminiError(RuntimeError):
    def __init__(self, detail: str, *, status: int | None = None) -> None:
        super().__init__(detail)
        self.status = status


class GeminiExtractor:
    def __init__(self, policy: PolicyEngine, on_authorized: Callable[[str], None] | None = None) -> None:
        self.policy = policy
        self.on_authorized = on_authorized
        self.tokens = 0
        self.cost = Decimal(0)
        self.model = ""

    def extract(self, text: str, emails_processed: int) -> BillRecord:
        key = gemini_key()
        if not key:
            raise GeminiError("Set LLM_API_KEY for Gemini extraction")
        configured = os.getenv("LLM_MODEL", _MODEL)
        if configured not in _RATES:
            raise GeminiError("Use gemini-3.5-flash-lite, gemini-2.5-flash, or gemini-2.5-flash-lite for LLM_MODEL")

        # The original model aliases a different API and pricing contract after its shutdown.
        if not self.model:
            self.model = (_LITE_MODEL if configured == _LEGACY_FLASH and datetime.now(UTC).date() >= _FLASH_END
                          else configured)
        try:
            return self._extract(text, emails_processed, key)
        except GeminiError as error:
            if error.status != 404 or self.model != _LEGACY_FLASH:
                raise
            self.model = _LITE_MODEL
            return self._extract(text, emails_processed, key)

    def _authorize(self, operation: str, estimate: Decimal, emails_processed: int) -> None:
        self.policy.check_action(
            "extract_bill_json", cost_usd=self.cost, estimated_call_cost_usd=estimate,
            emails_processed=emails_processed,
        )
        if self.on_authorized:
            self.on_authorized(f"Gemini {operation} via {self.model}")

    def _cost(self, input_tokens: int, output_tokens: int) -> Decimal:
        input_rate, output_rate = _RATES[self.model]
        return (input_tokens * input_rate + output_tokens * output_rate) / Decimal("1000000")

    def _extract(self, text: str, emails_processed: int, key: str) -> BillRecord:
        contents = [{"parts": [{"text": text}]}]
        request = {"contents": contents, "systemInstruction": {"parts": [{"text": _INSTRUCTION}]}}
        headers = {"x-goog-api-key": key}
        self._authorize("countTokens", Decimal(0), emails_processed)
        count_request = {"generateContentRequest": {"model": f"models/{self.model}", **request}}
        count = self._post("countTokens", count_request, headers)["totalTokens"]
        self._authorize("generateContent", self._cost(count, _MAX_OUTPUT), emails_processed)
        config = {"responseMimeType": "application/json", "maxOutputTokens": _MAX_OUTPUT}
        if self.model == _MODEL:
            config["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
        else:
            config.update(temperature=0, thinkingConfig={"thinkingBudget": 0})
        request["generationConfig"] = config
        result = self._post("generateContent", request, headers)
        usage = result.get("usageMetadata")
        if usage is None:
            raise GeminiError("Gemini returned no usage information")
        self.tokens += usage["totalTokenCount"]
        self.cost += self._cost(usage["promptTokenCount"], usage.get("candidatesTokenCount", 0)
                                + usage.get("thoughtsTokenCount", 0))
        self.policy.check_cost(self.cost, emails_processed=emails_processed)
        try:
            answer = result["candidates"][0]["content"]["parts"][0]["text"]
            return BillRecord.model_validate_json(answer)
        except (IndexError, KeyError, ValueError):
            raise GeminiError("Gemini did not return a usable bill record") from None

    def _post(self, operation: str, data: dict, headers: dict) -> dict:
        try:
            response = httpx.post(f"{_BASE}/{self.model}:{operation}", json=data, headers=headers, timeout=20)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            raise GeminiError(f"Gemini {operation} returned HTTP {status}", status=status) from None
        except (httpx.RequestError, ValueError):
            raise GeminiError(f"Gemini {operation} failed") from None
