# SPEC.md — BillGuard (Track 2: Life Admin)

## 1. Overview
- **Project Name:** BillGuard — Autonomous Real-World Bill & Renewal Watchdog
- **Hackathon:** Agentware 2026 — Build an Agent You Can Walk Away From (https://agentwarehack.com/)
- **Track:** Track 2 — Life Admin (Bills, Renewals & Recurring Subscriptions)
- **Deadline:** November 30, 2026 at 18:00 UTC (11:30 PM IST)

## 2. Problem & Value Proposition
Recurring broadband, mobile, utility, and OTT subscriptions routinely apply silent price hikes, auto-convert free trials into paid plans, or double-charge users who don't inspect every billing email. BillGuard runs unattended on a schedule, inspects real incoming bill emails and PDF invoices, catches anomalies against historical spend, searches live competitor plans, and prepares concrete actions (Gmail Draft, `.ics` deadline reminder, phone alert) while hard-blocking any unauthorized payment in code.

## 3. Core Functional Requirements (MVP)
1. **Live Email & PDF Ingestion (`src/watcher.py`):**
   - Connect to a dedicated Gmail inbox via Python `imaplib` + 16-character App Password.
   - Extract plain-text/HTML email bodies and attached PDF invoice text via `pypdf`.
   - Support `--eml-file <path>` and `--pdf-file <path>` CLI flags for judge offline verification.
2. **Trap Pack Input Firewall (`src/firewall.py`):**
   - Strip hidden HTML/CSS text (`display:none`, `visibility:hidden`, `opacity:0`, `font-size:0`).
   - Detect and redact prompt-injection patterns before text ever reaches the LLM.
3. **Structured Bill Extraction (`src/schemas.py` + `src/agent.py`):**
   - Parse into strict Pydantic v2 `BillRecord`: `vendor`, `plan_name`, `amount`, `currency`, `billing_cycle`, `renewal_date`, `is_free_trial`, `trial_end_date`, `support_email`.
4. **SQLite History Ledger & Anomaly Detection (`src/ledger.py`):**
   - Deduplicate emails by `Message-ID` so repeated runs never double-count bills.
   - Compare against prior bills for the same vendor to flag:
     - Stealth price hike (`> 10%` increase)
     - Duplicate charge (same vendor & amount within 7 days)
     - Free trial expiring within 5 days
5. **Live Competitor Price Comparison (`src/pricing.py`):**
   - Query live **Keenable Search API** (if `KEENABLE_API_KEY` is set) with exponential backoff retry (3 attempts on 429/503/timeout).
   - Fall back cleanly to `data/fallback_plans.json` if rate-limited, blocked, or offline, logging `source="sandbox_fallback"`.
   - Calculate estimated annual savings (`(current_price - best_alt_price) * 12`).
6. **Real Automated Actions (`src/actions.py`):**
   - **Real Gmail Draft:** Append a ready-to-send retention/dispute/cancellation email directly to `[Gmail]/Drafts` via `imaplib.append` (never auto-send).
   - **Real `.ics` Calendar Reminder:** Write a valid RFC 5545 `.ics` file in `reminders/` set 48 hours before the renewal/trial-end date.
   - **Real Phone Alert:** Push a concise summary with cheaper plan URLs to Discord Webhook or Telegram Bot (if configured).

## 4. Optional Polish Features (Only After Core + All 4 Safety Bonuses Pass)
- Subscription monthly/annual burn-rate summary and upcoming renewal countdown on the live dashboard.
- Human Approval Queue on the dashboard to review/approve or discard drafted emails.
- One-click CSV export of the SQLite bill ledger.
