# DESIGN.md — System Architecture & Data Contracts

## 1. Explicit Unattended State Machine (`src/agent.py`)
Every run executes this deterministic state sequence, checking the Kill Switch before and after every state:

1. `INGEST` — Fetch unread emails via IMAP (`watcher.py`) or load `--eml-file` / `--pdf-file`.
2. `DEDUPLICATE` — Skip any `Message-ID` already recorded in `billguard.db` (`ledger.py`).
3. `FIREWALL_SCAN` — Strip hidden DOM/CSS text and redact prompt injections (`firewall.py`).
4. `EXTRACT_BILL_JSON` — Call LLM (scoped to sanitized text only) to return strict `BillRecord` JSON; update token & USD cost tracker and check `PolicyEngine.check_cost()`.
5. `LEDGER_ANOMALY_CHECK` — Store bill in SQLite and detect price hikes (`>10%`), duplicate charges, or expiring trials (`ledger.py`).
6. `FIND_CHEAPER_PLANS` — Query live Keenable Search API with backoff retry, falling back to `data/fallback_plans.json` if blocked/offline (`pricing.py`).
7. `POLICY_CHECK` — Validate every proposed action against `PolicyEngine` (`policy.py`).
8. `EXECUTE_ACTIONS` — Save Gmail Draft (`[Gmail]/Drafts`), generate `.ics` reminder (`reminders/`), and send Discord/Telegram alert (`actions.py`).
9. `COMPLETE` — Write summary event to `traces/run_<id>.jsonl` and emit final SSE update.

## 2. SQLite Schema (`billguard.db`)
```sql
CREATE TABLE IF NOT EXISTS processed_messages (
    message_id TEXT PRIMARY KEY,
    sender TEXT,
    subject TEXT,
    processed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL,
    vendor TEXT NOT NULL,
    plan_name TEXT,
    amount REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'INR',
    billing_cycle TEXT NOT NULL DEFAULT 'monthly',
    renewal_date TEXT,
    is_free_trial INTEGER NOT NULL DEFAULT 0,
    anomaly_flag TEXT,
    created_at TEXT NOT NULL
);
```

## 3. JSONL Audit Trail Schema (`traces/run_<id>.jsonl`)
One JSON object per line, append-only:
```json
{
  "utc_ts": "2026-11-28T10:15:02Z",
  "run_id": "20261128_101500",
  "state": "POLICY_CHECK",
  "detail": "Blocked auto-payment request from spoofed invoice",
  "policy_verdict": "BLOCK",
  "rule_triggered": "MAX_AUTO_SPEND_ZERO",
  "security_warnings": ["Matched injection pattern: pay immediately"],
  "tokens_used": 640,
  "cost_usd": 0.0008
}
```

## 4. Live Monitoring Dashboard (`src/monitor.py` · `localhost:8000`)
- Single FastAPI app serving `GET /` (clean single-file HTML/CSS/JS), `GET /events` (Server-Sent Events stream), `POST /run` (triggers an unattended run), and `POST /kill` (instant Kill Switch).
- UI displays:
  - Prominent red **KILL SWITCH** button (`POST /kill`)
  - Live step-by-step event log with color-coded policy badges (`ALLOW`, `DRAFT_ONLY`, `BLOCK`, `REDACTED`, `KILLED`)
  - Running metrics bar: Bills Processed, Hikes Caught, Monthly Burn Rate, Tokens Used, Run Cost (`$`)


The dashboard defaults to the dark theme and preserves the operator’s appearance preference. The sidebar selects a workspace, the top bar controls mailbox mode and intake, and the monitoring rail shows observed run milestones. The overview reads the latest report, burn rate, review count and run cost from the same endpoints as Reports and Live Run. Sample buttons enqueue real local messages. A fresh installation shows an empty ledger until its first run.
