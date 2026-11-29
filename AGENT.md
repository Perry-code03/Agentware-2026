# BillGuard · Agentware 2026

**Track 2 — Life Admin.** BillGuard reads invoices and renewal notices, tracks recurring costs, flags price hikes and duplicates, compares alternatives, and prepares calendar reminders and drafts for review.

**Model.** Gemini `gemini-3.5-flash-lite` extracts fields, transcribes images and scanned PDFs, and runs a planner capped at six tool turns per bill. With no API key, the deterministic parser works on text and selectable-text PDFs. Scans and photos that require vision go to review when vision is unavailable.

## Run the zero-key demo

Use Python 3.12 from the repo root and leave the optional credentials blank.

```sh
python -m pip install -r requirements.txt
python -m uvicorn src.monitor:app --host 127.0.0.1 --port 8000
```

Open [the dashboard](http://127.0.0.1:8000). In another terminal, run:

```sh
python -m scripts.test_bill_generator --type normal --deliver mock
```

The daemon checks the mock inbox every 20 seconds. The dashboard shows the report and trace. `GET /mock-mail` lists inbox and drafts. `POST /mock-mail/send?kind=trial` injects a trial notice. Run the duplicate generator twice to exercise duplicate detection. For a hike against a clean ledger, seed a prior bill before injecting the hike:

```sh
python -m src.ledger --seed-history --vendor "AirNet Fiber Broadband" --amount 899
python -m scripts.test_bill_generator --type hike --deliver mock
```

Mock mailbox runs use local files, deterministic parsing, and fallback prices. Mock mailbox runs do not use model credits or send webhook alerts. It is automatic when Gmail credentials are unset or placeholders. Set `MAIL_MODE=gmail` to switch the copied `.env.example` to Gmail with valid credentials. To exercise draft approval in mock mode, configure `BILLGUARD_VENDOR_CONTACTS={"AirNet Fiber Broadband":"billing@airnet.example.invalid"}` locally and approve a held draft in the dashboard. The generator also supports `folder`, `eml`, and explicit `gmail` delivery. The Gmail delivery option appends a synthetic message as unread to the configured inbox.

## Architecture

- The watcher reads Gmail through read-only IMAP or loads the local mock mailbox. The 20-second daemon also watches `incoming_bills/`. Dashboard uploads and optional Telegram Bot inputs enter the same analysis pipeline.
- The DOM/PDF firewall inspects HTML and extracted document text for injected instructions. Vision transcriptions pass through the firewall before field extraction and decisions.
- SQLite deduplicates messages, stores bill history and reports, and applies monthly budget, price-hike, trial, and savings rules. The pricing adapter uses live public search when available and labels local fallback results.
- FastAPI streams execution and structured reports to the dashboard. The optional Telegram Bot accepts bills and offers status and kill commands. JSONL traces record policy decisions, timing, and model usage.
- The supervisor runs bill processing and approval actions in subprocesses so the Kill Switch can interrupt network calls. The switch pauses automatic intake and records `KILLED_BY_USER` for interrupted bill runs.

## Model tools

| Tool | Arguments |
| --- | --- |
| `check_bill_history` | `vendor, amount, currency` |
| `search_cheaper_plans` | `vendor, category, current_price, currency` |
| `draft_dispute_email` | `vendor, to_email, old_price, new_price, competitor_url` |
| `create_calendar_reminder` | `vendor, due_date, amount` |
| `queue_human_approval` | `vendor, action_type, summary, draft_body` |

## Scoped permissions

Policy checks run in Python outside the model. Autonomous spending is zero. Email is draft-only, recipient addresses must match configured vendor contacts, and drafts with recipients require human approval before mailbox storage. Local calendar files and approved drafts stay in the configured folders. Gmail mode uses read-only inbox access for intake and appends approved drafts to Gmail Drafts. The synthetic fixture CLI has a separate explicit inbox append. The run limits are ten emails and a $0.25 model cost ceiling. Telegram and webhook notifications require local configuration.
