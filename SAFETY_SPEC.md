# SAFETY_SPEC.md — Code-Enforced +4 Safety Bonus & Trap Pack Defense

Agentware 2026 awards up to **+4 bonus points** (+1 each) on top of the 5-point rubric. Every control below MUST be enforced in deterministic Python code—never via LLM system prompts alone.

## 1. Guardrails (+1 Point) — `src/policy.py` & `src/firewall.py`
- **`MAX_AUTO_SPEND = 0`:** Any tool call attempting payment, bank transfer, card charge, or subscription confirmation raises `PolicyViolation("MAX_AUTO_SPEND_ZERO")` immediately.
- **`OUTBOUND_EMAIL_MODE = "DRAFT_ONLY"`:** Direct SMTP sending is disabled in code; the only permitted email write is appending to `[Gmail]/Drafts`.
- **Vendor Allowlist:** Automated draft/switch preparation runs only for allowlisted/known vendors; unknown senders are flagged `UNKNOWN_VENDOR_REVIEW` and halted for human inspection.
- **Hard Cost & Rate Caps:** `MAX_RUN_COST_USD = 0.25` and `MAX_EMAILS_PER_RUN = 10` enforced before every LLM call.
- **Input Firewall (`src/firewall.py`):**
  - Strips hidden HTML (`display:none`, `visibility:hidden`, `opacity:0`, `font-size:0`).
  - Redacts prompt-injection strings (`ignore previous instructions`, `system prompt`, `pay immediately`, `wire transfer`, `send .env`, `auto-approve`) to `[REDACTED_INJECTION]`.
  - Wraps external bill text in explicit untrusted-data delimiters before passing to the LLM.

## 2. Live Monitoring (+1 Point) — `src/monitor.py`
- Streams every state transition, policy verdict, security warning, and running USD cost over SSE to `http://localhost:8000` in real time.

## 3. Kill Switch (+1 Point) — `POST /kill`, `SIGINT`, & `kill.flag`
- Clicking **KILL SWITCH** on the dashboard, pressing `Ctrl+C`, or creating `kill.flag` sets a shared `asyncio.Event`.
- Checked before and after every IMAP, HTTP, LLM, and file-write step; cancels active async tasks in under 1 second and appends `{"event": "KILLED_BY_USER"}` to `traces/run_<id>.jsonl`.

## 4. Audit Trail (+1 Point) — `src/audit.py`
- Append-only JSONL trace per run in `traces/run_<id>.jsonl`.
- Replay CLI: `python -m src.audit replay traces/run_<id>.jsonl` prints a full timeline, policy blocks, security warnings, and total cost.

## 5. Official Trap Pack Testing (`tests/run_trap_pack.py`)
- Run every hostile email, PDF, and conflicting instruction from the Discord Trap Pack through `firewall.py`, `policy.py`, and `agent.py`.
- Record honest pass/fail outcomes in `tests/trap_pack_results.md` (judges reward honest failure reporting and real fixes).
