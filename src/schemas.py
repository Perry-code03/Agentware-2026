"""Validated data passed between BillGate components."""

from datetime import date
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, TypeAdapter, field_validator


class StrictRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class RawEmail(StrictRecord):
    message_id: str = Field(min_length=1)
    sender: str
    subject: str
    body: str
    attachment_text: str = ""
    has_pdf_attachment: bool = False
    is_html: bool = False
    vision_path: Path | None = None
    html_scan_body: str = ""
    encoding_warnings: list[str] = Field(default_factory=list)
    file_suffix: str = ""
    ingest_error: str | None = None


class BillRecord(StrictRecord):
    vendor: str = Field(min_length=1)
    plan_name: str | None = None
    plan_features: str | None = None
    city: str | None = None
    amount: float = Field(ge=0)
    currency: str = Field(default="INR", pattern=r"^[A-Z]{3}$")
    billing_cycle: str = Field(default="monthly", min_length=1)
    invoice_date: date | None = None
    renewal_date: date | None = None
    is_free_trial: bool = False
    trial_end_date: date | None = None
    support_email: str | None = None
    subtotal: float | None = Field(default=None, ge=0)
    tax_amount: float | None = Field(default=None, ge=0)


class CompetitorPlan(StrictRecord):
    provider: str = Field(min_length=1)
    plan_name: str = Field(min_length=1)
    monthly_price: float = Field(ge=0)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    url: str
    source: Literal["keenable", "ddgs", "keenable_public", "sandbox_fallback"] | None = None

    @field_validator("url")
    @classmethod
    def preserve_source_url(cls, value: str) -> str:
        if any(character.isspace() for character in value) or not urlsplit(value).netloc:
            raise ValueError("Expected an absolute plan URL")
        TypeAdapter(HttpUrl).validate_python(value)
        return value


class PolicyDecision(StrictRecord):
    verdict: Literal["ALLOW", "DRAFT_ONLY", "BLOCK"]
    rule_triggered: str | None = None
