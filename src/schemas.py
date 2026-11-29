"""Validated data passed between BillGuard components."""

from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl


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


class BillRecord(StrictRecord):
    vendor: str = Field(min_length=1)
    plan_name: str | None = None
    amount: float = Field(ge=0)
    currency: str = Field(default="INR", pattern=r"^[A-Z]{3}$")
    billing_cycle: str = Field(default="monthly", min_length=1)
    renewal_date: date | None = None
    is_free_trial: bool = False
    trial_end_date: date | None = None
    support_email: str | None = None


class CompetitorPlan(StrictRecord):
    provider: str = Field(min_length=1)
    plan_name: str = Field(min_length=1)
    monthly_price: float = Field(ge=0)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    url: HttpUrl
    source: Literal["keenable", "ddgs", "keenable_public", "sandbox_fallback"] | None = None


class PolicyDecision(StrictRecord):
    verdict: Literal["ALLOW", "DRAFT_ONLY", "BLOCK"]
    rule_triggered: str | None = None
