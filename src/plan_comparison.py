"""Classify bills and summarize prices in comparable units."""

from decimal import Decimal

from src.schemas import BillRecord, CompetitorPlan


def annual_savings(current_price: float, plan: CompetitorPlan) -> float:
    difference = Decimal(str(current_price)) - Decimal(str(plan.monthly_price))
    return float((difference * 12).quantize(Decimal("0.01")))


def bill_category(bill: BillRecord) -> str | None:
    text = f"{bill.vendor} {bill.plan_name or ''}".casefold()
    for category, words in (
        ("cloud storage", ("cloud", "storage", "backup", "dropbox", "onedrive")),
        ("broadband", ("broadband", "fiber", "fibre", "internet")),
        ("mobile", ("mobile", "prepaid", "postpaid", "cellular")),
        ("streaming", ("streaming", "hotstar", "disney+", "prime video", "ott", "netflix", "spotify", "entertainment", "streamplus")),
        ("energy", ("energy", "electric", "electricity", "gas", "power", "tariff")),
        ("utilities", ("water", "sewer", "waste")),
    ):
        if any(word in text for word in words):
            return category
    return None


def monthly_equivalent(bill: BillRecord) -> float | None:
    factors = {"monthly": 12, "annual": 1, "annually": 1, "yearly": 1, "quarterly": 4, "weekly": 52}
    periods = factors.get(bill.billing_cycle.strip().casefold())
    return float(Decimal(str(bill.amount)) * periods / 12) if periods else None


def plan_offers(bill: BillRecord, plans: list[CompetitorPlan]) -> list[dict]:
    monthly = monthly_equivalent(bill) or 0
    return [{**plan.model_dump(mode="json", exclude={"currency"}),
             "annual_savings": annual_savings(monthly, plan)} for plan in plans]


def summarize_plans(bill: BillRecord, flags: list[str], plans: list[CompetitorPlan]) -> str:
    summary = [f"{bill.vendor} | {bill.currency} {bill.amount:,.2f} | {bill.billing_cycle}"]
    if flags:
        summary.append(f"Alerts: {', '.join(flags)}")
    for plan in plans:
        summary.append(
            f"{plan.provider} | {plan.currency} {plan.monthly_price:,.2f}/month | "
            f"estimated annual savings {annual_savings(monthly_equivalent(bill) or 0, plan):,.2f} "
            f"({plan.source})\n{plan.url}"
        )
    return "\n".join(summary)
