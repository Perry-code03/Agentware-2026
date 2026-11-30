"""Check structured market searches and evidence-backed savings."""

import pytest

from src import plan_comparison, pricing
from src.local_extraction import extract_local


@pytest.mark.parametrize(("vendor", "features", "currency", "category", "country", "city"), [
    ("Peak Fitness", "Monthly gym pass", "INR", "gym membership", "India", "Mumbai"),
    ("CloudVault", "2TB storage", "USD", "cloud storage", "US", ""),
    ("PhoneCo", "Mobile postpaid 50 GB", "GBP", "mobile postpaid", "UK", ""),
    ("Northstar", "Studio Premium", "EUR", "subscription", "Europe", ""),
])
def test_category_market_and_features_make_targeted_queries(monkeypatch, vendor, features, currency, category, country, city):
    monkeypatch.delenv("USER_CITY", raising=False)
    bill = extract_local(f"Vendor: {vendor}\nPlan Name: {features}\nTotal Due: {currency} 1200\nBilling Cycle: Annual")
    search = plan_comparison.build_plan_search(bill)
    assert (search.category, search.country, search.city) == (category, country, city)
    assert (search.plan_features, search.current_amount, search.billing_cycle) == (features, 1200, "annual")
    queries = search.queries(2026)
    assert all(category in query and currency in query and country in query for query in queries)
    assert features in queries[0] and vendor in queries[1] and "1200" not in "".join(queries)


def test_invoice_city_overrides_settings_and_only_city_leaves_address(monkeypatch):
    monkeypatch.setenv("USER_CITY", "Mumbai")
    bill = extract_local("Vendor: Peak Fitness\nTotal Due: INR 1200\n"
                         "Service Address: 45 Park Road,\nPune, Maharashtra 411001, India")
    search = plan_comparison.build_plan_search(bill, user_city="Bengaluru")
    assert search.city == "Pune"
    assert all("Pune" in q and "Park Road" not in q and "411001" not in q for q in search.queries(2026))
    assert plan_comparison.build_plan_search(bill.model_copy(update={"city": None}), user_city="Goa").city == "Goa"


def test_online_only_verified_lower_prices_top_three_and_clean_names(monkeypatch):
    monkeypatch.setattr(pricing, "load_dotenv", lambda: None)
    monkeypatch.delenv("KEENABLE_API_KEY", raising=False)
    monkeypatch.setattr(pricing, "_keenable", lambda *_: [])
    rows = [
        {"title": "Cult.fit Pro Monthly: everything you need to know | News", "url": "https://cult.fit/pro?plan=1",
         "snippet": "INR 599/month"},
        {"title": "Gold's Gym Basic", "url": "https://gold.example/basic", "snippet": "INR 899/month"},
        {"title": "Anytime Fitness Classic", "url": "https://anytime.example/classic", "snippet": "INR 999/month"},
        {"title": "Other Gym", "url": "https://other.example/pass", "snippet": "INR 1,100/month"},
        {"title": "Same Price", "url": "https://same.example/pass", "snippet": "INR 1,200/month"},
        {"title": "Too Expensive", "url": "https://costly.example/pass", "snippet": "INR 1,299/month"},
        {"title": "Wrong Currency", "url": "https://wrong.example/pass", "snippet": "USD 29/month"},
        {"title": "Sign-up Fee", "url": "https://fee.example/pass", "snippet": "Registration fee INR 99"},
    ]
    monkeypatch.setattr(pricing, "_ddgs", lambda _: rows)
    bill = extract_local("Vendor: Peak Fitness\nPlan Name: Monthly gym pass\nTotal Due: INR 1200")
    alternatives = pricing.find_cheaper_plans(plan_comparison.build_plan_search(bill))
    assert [plan.monthly_price for plan in alternatives] == [599, 899, 999]
    assert alternatives[0].plan_name == "Cult.fit Pro Monthly"
    assert str(alternatives[0].url) == "https://cult.fit/pro?plan=1"
    assert plan_comparison.plan_offers(bill, alternatives)[0]["annual_savings"] == 7212
    del rows[:4]
    assert pricing.find_cheaper_plans(plan_comparison.build_plan_search(bill)) == []


@pytest.mark.parametrize(("vendor", "details", "category", "currency", "total", "title", "text", "decoy", "expected"), [
    ("CloudVault", "2TB storage", "cloud storage", "USD", 120, "Nimbus Plus 2TB | Latest news",
     "USD 96 per year", "CAD $5/month", "Nimbus Plus 2TB"),
    ("PhoneCo", "Mobile postpaid 50 GB", "mobile postpaid", "INR", 3600,
     "Jio Postpaid ₹199 per month — full details", "Plan includes 50 GB", "Monthly fixed charge INR 99",
     "Jio Postpaid ₹199"),
])
def test_verified_cloud_and_mobile_offers(monkeypatch, vendor, details, category, currency, total, title, text, decoy,
                                         expected):
    monkeypatch.setattr(pricing, "load_dotenv", lambda: None)
    monkeypatch.delenv("KEENABLE_API_KEY", raising=False)
    monkeypatch.setattr(pricing, "_keenable", lambda *_: [])
    rows = [{"title": title, "body": text, "href": "https://provider.example/pricing?term=annual"},
            {"title": "Decoy", "body": decoy, "href": "https://decoy.example/pricing"}]
    monkeypatch.setattr(pricing, "_ddgs", lambda query: rows)
    bill = extract_local(f"Vendor: {vendor}\nPlan Features: {details}\nTotal Due: {currency} {total}"
                         "\nBilling Cycle: per year")
    request = plan_comparison.build_plan_search(bill)
    assert request.category == category and details in request.queries(2026)[0]
    [offer] = pricing.find_cheaper_plans(request)
    assert offer.plan_name == expected and offer.monthly_price < total / 12
    assert offer.url == rows[0]["href"]


def test_blank_configured_city_uses_country_and_rules_override_it(monkeypatch):
    monkeypatch.setenv("USER_CITY", "")
    bill = extract_local("Vendor: Peak Fitness\nTotal Due: INR 1200")
    request = plan_comparison.build_plan_search(bill)
    assert request.city == "" and request.country == "India"
    assert plan_comparison.build_plan_search(bill, user_city="Bengaluru").city == "Bengaluru"


def test_address_with_no_city_and_zero_price_trial_are_not_comparison_evidence():
    assert plan_comparison.invoice_city("Billing Address: 45 Park Road\nSample Customer") is None
    trial = {"title": "Free Trial", "body": "USD 0 per month for the first 2 months", "href": "https://vpn.example/trial"}
    free = {"title": "VPN personal tier", "body": "Always free: USD 0 per month", "href": "https://vpn.example/free"}
    [plan] = pricing._live_plans([trial, free], "USD", "ddgs")
    assert plan.monthly_price == 0 and plan.url == free["href"]
