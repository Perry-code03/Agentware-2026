# BillGate v0.1.0 · Agentware 2026

**Track 2 — Life Admin.** BillGate reads invoices and renewal notices, tracks recurring costs, flags price hikes and duplicates, compares alternatives, and prepares calendar reminders and drafts for review.

**Model.** Gemini `gemini-3.5-flash-lite` extracts fields from sanitized text and runs a planner capped at six tool turns per bill. With no API key, the deterministic parser works on text and selectable-text PDFs. RapidOCR transcribes scans and photos locally. The firewall checks the transcript and the outbound scrubber redacts recognized sensitive patterns before text-only Gemini extraction. If OCR fails, `ALLOW_CLOUD_VISION=false` queues human review. Explicit opt-in with Gemini enabled permits raw-file transcription.

## Choose an intake mode

After installing the requirements in a Python 3.12 virtual environment, run `python -m src.setup` from the project root. [Installation and launch](README.md)

- **Judge / Sandbox Mode** uses Mock Gmail, local `.ics` files, and no Telegram. Choose **Skip Key (Offline Rule Fallback)** for zero model credits. Launch Watchtower and click **Send Normal Bill**, then **Send Hike Bill** or **Send Duplicate**. **Clear DB** replays the sample pool and archives the active traces.
- **Real User Mode** offers optional Gemini, a verified Gmail IMAP connection with local calendar reminders, or Google OAuth for Gmail and Calendar. The wizard also configures Telegram and budget rules. Each teammate using OAuth needs their own local grant and, while the consent screen is in Testing, a test-user entry.

The dashboard opens at [127.0.0.1:8000](http://127.0.0.1:8000). For a headless demo, use `python -m src.setup --defaults --yes`, then `python -m uvicorn src.monitor:app --host 127.0.0.1 --port 8000`. The mock sender endpoint also accepts `POST /mock-mail/send?kind=trial`. From another terminal, `python -m scripts.test_bill_generator --type normal --deliver mock` queues a selectable-text sample invoice.

## Architecture

- The watcher reads unread Gmail via Google OAuth or IMAP, or loads the local mock mailbox. The daemon checks the selected inbox and watches `incoming_bills/` about every 20 seconds while idle. Dashboard uploads and optional Telegram Bot inputs enter the same analysis pipeline.
- The DOM/PDF firewall inspects HTML and extracted document text for injected instructions. Vision transcriptions pass through the firewall before field extraction and decisions.
- SQLite deduplicates messages, stores bill history and reports, and applies monthly budget, price-hike, trial, and savings rules. The pricing adapter uses live public search when available and labels local fallback results.
- FastAPI streams execution and structured reports to the dashboard. In the configured private chat, the Telegram bot accepts bills, sends reports, and handles **Approve & Create Draft** and **Dismiss**. The same review queue is available through `/approvals`, `/approve ID`, and `/reject ID`. `/scan`, `/status`, `/kill`, and `/resume` control intake. Hash-chained JSONL files in `traces/` record policy decisions, timing, and model usage.
- With a known deadline and a positive balance, ordinary bills get a payment reminder unless a cheaper online plan was found. A bundled fallback price alone does not suppress it. Trials keep their cancellation reminders regardless of cheaper plans. Reminders normally fire two days ahead, or on the deadline for trials ending today or tomorrow. The same rule drives local calendar files and connected Google Calendar. [Reminder scheduling](src/reminder_schedule.py)
- The supervisor runs bill processing and approval actions in subprocesses so the Kill Switch can interrupt network calls. The published run interrupted local OCR in 26.1 ms. [Kill trace](traces/examples/kill.jsonl) The switch pauses automatic intake and records `KILLED_BY_USER` for interrupted bill runs.

## Model tools

| Tool | Arguments |
| --- | --- |
| `check_bill_history` | `vendor, amount, currency` |
| `search_cheaper_plans` | `vendor, category, current_price, currency` |
| `draft_dispute_email` | `vendor, to_email, old_price, new_price, competitor_url` |
| `create_calendar_reminder` | `vendor, due_date, amount` |
| `queue_human_approval` | `vendor, action_type, summary, draft_body` |

## Scoped permissions

Policy checks run in Python outside the model. The locked guardrails are `MAX_AUTO_SPEND=0` and `DRAFT_ONLY`, recipient addresses must match configured vendor contacts, and drafts with recipients require human approval before mailbox storage. Local calendar files and approved drafts stay in the configured folders. Google OAuth requests Gmail read and compose access plus Calendar access. The application reads inbox messages, creates eligible calendar events without guests, and saves approved drafts. The IMAP path opens the inbox read-only and can append an approved draft to Gmail Drafts. The synthetic fixture CLI has a separate explicit inbox append. The run limits are ten emails and a $0.25 model cost ceiling. Telegram and webhook notifications require local configuration.
