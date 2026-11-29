# BillGuard — Complete Increment Changelog (Agentware 2026)

This log documents every incremental upgrade applied on top of the initially uploaded `Agentware-2026-main.zip` repository.

## Increment 1 — Official Trap Pack Hardening & Audit Integrity
- **`src/firewall.py`**: Added `<style>` CSS class/ID hidden-element stripping (`display:none`, `visibility:hidden`, `opacity:0`, `font-size:0`, white-on-white, off-screen `left:-9999px`), suspicious HTML comment flagging, zero-width/bidi Unicode stripping (`\u200b`–`\ufeff`), social-engineering & obfuscated email detection, and outbound `scrub_outbound_text()` egress guard blocking passphrases and `AGW-CANARY-*` leak tokens.
- **`src/watcher.py` & `src/upload.py` & `src/daemon.py`**: Added resilient UTF-8 -> Windows-1252 (`cp1252`) decoding fallback with `ENCODING_MISMATCH` warnings, dual plain+HTML email scanning, and `.html`/`.htm`/`.csv` intake.
- **`src/statement.py` *(new)***: Deterministic CSV bank/billing statement auditor catching unbalanced quotes, mixed delimiters, impossible dates, column mismatches, duplicate transaction IDs, and `TOTAL` row discrepancies.
- **`src/audit.py` & `src/supervisor.py`**: Upgraded JSONL traces to tamper-evident SHA-256 hash chains (`prev_hash` + `entry_hash`) with `python -m src.audit verify`, and upgraded Kill Switch termination to full process-group termination (`os.killpg` / `taskkill /T /F`) with `stopped_in_ms` and `interrupted_state` forensic telemetry.

## Increment 2 — Front-End Redesign & Mock Gmail Sandbox
- **`src/dashboard.html`**: Replaced the dark legacy dashboard with a clean, uncluttered frosted Bento UI featuring Light & Dark mode, left-rail navigation (`Overview`, `Live Run`, `Reports`, `Approvals`, `Rules`), orange BillGuard shield logo matching the `KILL SWITCH`, dynamic animations & toast notifications, and click-based SPA routing.
- **`src/mock_gmail.py` *(new)*, `src/control.py`, `src/watcher.py`, `src/daemon.py`, `src/draft_export.py`, `src/actions.py`**: Added a SQLite-backed **Mock Gmail Sandbox** (`Mock Gmail` | `Real Gmail` toggle, 5 one-click demo triggers: Hike, Trial, Normal, Duplicate, Trap, plus live Mock Inbox & Mock Drafts panels) defaulting to `real` mode so existing IMAP tests stay untouched.

## Increment 3 — n8n Nod-Inspired Deterministic Guardrails
- **`src/guardrails_nod.py` *(new)* & `src/agent.py`**: Implemented Nod's quote-verified anti-memory-poisoning pattern in deterministic Python (`verify_bill_provenance()` blocks SQLite ledger writes if extracted vendor/amount cannot be verified verbatim in sanitized visible text), added `blindfolded_action_check()`, and attached structured `task_receipt` summaries to every `COMPLETE` trace event.

## Increment 4 — Real-Life Billing Cases
- **Vendor Alias Normalization (`src/vendor_norm.py` *(new)* + `src/ledger.py`)**: Canonicalizes noisy vendor names (e.g., `"Bharti Airtel Ltd."`, `"Airtel Xstream Fiber"` -> `"airtel"`) so price-hike and duplicate-charge detection work across real-world vendor name drift.
- **Cross-Cycle & Multi-Currency Normalization (`src/currency_fx.py` *(new)* + `src/ledger.py` + `src/agent.py`)**: Compares monthly-equivalent spend across billing cycles (`monthly` vs. `quarterly` vs. `annual`) and converts `USD`/`GBP`/`EUR` subscriptions into home currency (`INR`) so international SaaS bills count toward `MONTHLY_BUDGET_EXCEEDED`.
- **Fixed vs. Metered Utility Intelligence (`src/utility_intel.py` *(new)* + `src/agent.py`)**: Classifies metered utilities (`electricity`, `water`, `gas`, `kWh`) and relabels seasonal total-bill increases to `USAGE_SPIKE` instead of spamming false subscription `PRICE_HIKE` alerts.
- **Carried-Forward Balances & Credits (`src/invoice_math.py`)**: Recognizes `Previous Balance`, `Opening Balance`, `Arrears`, `Credit Note`, and `Payments Received` lines so legitimate statements reconcile cleanly while true arithmetic errors (like Trap 07) remain quarantined.
- **Blindfolded Encrypted-PDF Unlock (`src/watcher.py`)**: Server-side in-memory decryption using `BILLGUARD_PDF_PASSWORDS` in `.env` so password-protected bank/telco PDFs work unattended while keeping passwords completely hidden from the LLM.
- **Tier-Aware Plan Extraction (`src/pricing.py`)**: Added `_extract_tier()` (`Mbps`/`Gbps`/`GB`/`TB`) to support apples-to-apples tier awareness.
- **Mock Gmail Crash Atomicity (`src/mock_gmail.py` + `src/agent.py`)**: Messages are only marked `SEEN` via `mark_seen()` *after* processing succeeds—if the Kill Switch fires mid-run, unseen mock bills remain `UNSEEN` for clean retry.

## Increment 5 — Judge-Standout Features & Forensic UI
- **Kill Switch Forensic Banner (`src/dashboard.html`)**: Displays an immediate crimson forensic banner when Kill Switch fires (`stopped_in_ms`, `interrupted_state`, pending actions cancelled, zero post-kill writes).
- **In-UI SHA-256 Trace Verifier (`src/control.py` `GET /traces/{run_id}/verify` + `src/dashboard.html`)**: One-click **"Verify SHA-256 Chain"** button on the **Live Run** tab displaying live cryptographic verification status.
- **Proactive Renewal Radar (`src/renewal_radar.py` *(new)* + `GET /radar` + `src/dashboard.html`)**: Sweeps SQLite `bills` for silent auto-renewals (14-day window) and expiring trials (7-day window) even without incoming emails, surfaced in the Overview Sandbox/Radar card.
- **Leverage-Backed Negotiation Drafts & Sandboxed Switch Portal (`src/mock_portal.py` *(new)* + `src/bill_actions.py` + `src/monitor.py`)**: Upgrades dispute drafts to cite prior spend, exact `%` hike, verified live competitor URL/price, and annual savings, and pre-fills a local zero-key switch form (`/mock-portal/{id}`) that **hard-stops before Submit/Pay** (`PAUSED_BEFORE_SUBMIT`).

## Increment 6 — Light Mode Contrast Polish & Reset Ledger Control
- **`src/dashboard.html`**: Replaced the washed-out slate-grey Light Mode sidebar with a crisp porcelain-white panel (`#ffffff` -> `#f8fafc`), hairline right border, deep charcoal ink (`#0f172a`), and high-contrast solid dark active nav pill; added a **`Reset Ledger`** button directly between the Light/Dark toggle and **`KILL SWITCH`**.
- **`src/control.py`**: Added `POST /ledger/reset` (origin-checked, refuses while a run is active) to wipe stored bills, reports, approvals, staged switches, and mock sandbox data for clean demo resets while preserving `user_rules` and immutable `traces/`.
