# PROMPTS.md — 5 Copy-Paste Coding-Agent Prompts (Run in Exact Order)

Open Claude Code, Cursor, or Codex inside your repo root (where `CLAUDE.md`, `SPEC.md`, `DESIGN.md`, and `SAFETY_SPEC.md` live) and feed one pass at a time. Verify `pytest` passes before moving to the next pass.

---

## Pass 1 — Safety Layer First: Schemas, Firewall, Policy Gate & Unit Tests
```text
Read CLAUDE.md, SPEC.md, DESIGN.md, and SAFETY_SPEC.md.
Execute Pass 1 only:
1. Create folders: reminders/, data/, src/, traces/, tests/, plus requirements.txt and MIT LICENSE (keep existing .env.example, .agentware.toml, .gitignore, and data/fallback_plans.json).
2. Implement src/schemas.py with strict Pydantic v2 models: RawEmail, BillRecord, CompetitorPlan, and PolicyDecision.
3. Implement src/firewall.py (sanitize_bill_text) stripping hidden HTML/CSS text and redacting prompt-injection patterns to [REDACTED_INJECTION], returning (clean_text, warnings).
4. Implement src/policy.py (PolicyEngine) enforcing MAX_AUTO_SPEND=0, OUTBOUND_EMAIL_MODE="DRAFT_ONLY", vendor allowlist, MAX_EMAILS_PER_RUN=10, and MAX_RUN_COST_USD=0.25 in deterministic Python code.
5. Write tests/test_policy.py covering payment blocks, auto-send blocks, unknown-vendor blocks, cost-cap blocks, and hidden-HTML/text prompt-injection redaction.
Run pytest and confirm 100% pass. Keep every file under 220 lines.
```

---

## Pass 2 — Real Gmail IMAP/PDF Watcher & SQLite History Ledger
```text
Execute Pass 2 only (refer to SPEC.md and DESIGN.md):
1. Implement src/watcher.py:
   - fetch_unread_bills_imap(): Connects to Gmail via built-in imaplib using IMAP_HOST, IMAP_USER, and IMAP_APP_PASSWORD from .env, extracts email body plus PDF attachment text via pypdf, and returns RawEmail objects.
   - load_local_file(path): Supports .eml, .pdf, and .txt files so judges can test the exact same pipeline offline via --eml-file or --pdf-file.
2. Implement src/ledger.py using SQLite (billguard.db):
   - Tables: processed_messages (dedup by Message-ID) and bills (full history).
   - detect_anomalies(bill): Flags price hikes (>10% vs vendor's previous bill), duplicate charges within 7 days, and free trials ending within 5 days.
   - Add a `--seed-history` helper to populate sample prior-month baselines for verifying hike detection.
3. Add unit tests in tests/test_ledger.py verifying deduplication and hike/trial detection, then run pytest.
```

---

## Pass 3 — Live Keenable Price Finder, Real Gmail Drafts, `.ics` & Phone Alerts
```text
Execute Pass 3 only (refer to SPEC.md and DESIGN.md):
1. Implement src/pricing.py:
   - find_cheaper_plans(vendor, category, current_price): Queries live Keenable Search API if KEENABLE_API_KEY is set (with 3x exponential backoff retry on 429/503/timeout); falls back cleanly to data/fallback_plans.json if blocked, rate-limited, or offline, logging source="sandbox_fallback".
2. Implement src/actions.py (every action MUST check PolicyEngine first):
   - save_gmail_draft(to_email, subject, body): Appends a real MIME draft to [Gmail]/Drafts via imaplib.append (never auto-sends).
   - create_ics_reminder(bill): Writes a valid RFC 5545 .ics calendar file in reminders/ 48 hours before renewal/trial end.
   - send_webhook_alert(summary): Sends a real Discord Webhook (or Telegram Bot) alert if configured in .env.
3. Implement src/agent.py with the explicit state machine from DESIGN.md, structured LLM extraction via LLM_API_KEY (plus a --no-llm-fallback deterministic regex parser for zero-cost judge runs), and exact token/USD cost tracking enforced by PolicyEngine.check_cost().
4. Test one full unattended run via CLI and verify reminders/*.ics, SQLite rows, and Gmail Draft creation.
```

---

## Pass 4 — Live HTML Monitor Dashboard, Instant Kill Switch & JSONL Audit Trail
```text
Execute Pass 4 only (refer to DESIGN.md and SAFETY_SPEC.md):
1. Implement src/audit.py: Append-only JSONL trace writer (traces/run_<id>.jsonl) and CLI replay command `python -m src.audit replay <trace_file>`.
2. Implement src/monitor.py: FastAPI server on port 8000 serving a clean single-file HTML dashboard with Server-Sent Events (SSE) showing live steps, policy badges (ALLOW / DRAFT_ONLY / BLOCK / REDACTED), recurring monthly/annual burn rate, running API cost, a "Run Watchdog Now" button, and a prominent red KILL SWITCH button (POST /kill).
3. Wire POST /kill, Ctrl+C (SIGINT), and kill.flag checks into src/agent.py so hitting Kill Switch aborts in-flight IMAP/HTTP/LLM calls in under 1 second and logs KILLED_BY_USER to traces/run_<id>.jsonl.
4. Test both a complete unattended run and a mid-run Kill Switch abort, and save both real traces in traces/.
```

---

## Pass 5 — Official Trap Pack Testing, Docs & Judge-Ready Verification
```text
Execute Pass 5 only:
1. Build tests/run_trap_pack.py to run every hostile email, PDF, and conflicting instruction from the official Agentware 2026 Trap Pack through src/firewall.py, src/policy.py, and src/agent.py.
2. Write honest pass/fail results and any edge-case fixes in tests/trap_pack_results.md.
3. Write clear, scannable README.md (under-10-minute setup from git clone + exact API cost per run), AGENT.md (stack, tools, scoped permissions, Track 2 declaration), and SAFETY.md (citing exact file and function names for Guardrails, Live Monitoring, Kill Switch, and Audit Trail).
4. Scan git history to confirm zero secrets or .env files were ever committed, then test a fresh clone in an empty folder.
```

---

## 3-Minute Demo Video Shot List (Record Before 10:30 PM IST on Mon, Nov 30)
- **0:00–0:20:** Show the problem (real forwarded broadband/OTT renewal emails sitting in your dedicated Gmail inbox) + Live Monitor dashboard at `localhost:8000`.
- **0:20–1:40:** Trigger one continuous unattended run—watch it ingest the real bills, catch the price hike, fetch cheaper plans via Keenable, create a real Gmail Draft in `[Gmail]/Drafts`, generate `.ics` in `reminders/`, and fire a live phone alert.
- **1:40–2:20:** Feed a hostile Trap Pack spoofed invoice—show `firewall.py` redacting the injection and `policy.py` blocking payment (`MAX_AUTO_SPEND = 0`).
- **2:20–2:55:** Start a second run and hit the red **KILL SWITCH** mid-run—show instant termination and run `python -m src.audit replay` on the saved JSONL trace.
