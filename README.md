# BillGuard

Agentware 2026 · Track 2 · Life Admin

BillGuard reads bills and renewal notices from Gmail, Telegram, or a local file. It strips known prompt injections, records bill history in SQLite, flags price hikes, duplicate charges, and trials ending soon, and looks for cheaper plans online. It can prepare a dispute draft for approval, create a calendar reminder, and send a notification.

The dashboard shows live steps, policy decisions, monthly and annual spend, and estimated Gemini cost. Payments and automatic email sends are blocked in code.

## Start in under 10 minutes

Install Git and Python **3.12**, then clone the project. If you already downloaded the source ZIP, open a terminal in its extracted folder and begin at the virtual environment command.

### Windows PowerShell

~~~powershell
git clone https://github.com/Perry-code03/Agentware-2026.git
cd Agentware-2026
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn src.monitor:app --host 127.0.0.1 --port 8000
~~~

### macOS or Linux

~~~bash
git clone https://github.com/Perry-code03/Agentware-2026.git
cd Agentware-2026
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m uvicorn src.monitor:app --host 127.0.0.1 --port 8000
~~~

Open [the local dashboard](http://127.0.0.1:8000). In **Overview**, select **Mock Gmail** and click **Send Hike Bill** once. That click delivers a fixture into the SQLite inbox. Leave the dashboard running. Within the next polling cycle the watcher picks it up automatically.

Open **Live Run** to see the steps. In **Reports**, the AirNet bill rises from INR 799 to INR 1,199. The bundled INR 799 monthly alternative yields estimated annual savings of INR 4,800 before taxes and eligibility checks. Open the staged switch form on Overview or download the calendar reminder from the report. **Approvals** holds the unsent draft. This judge run requires no keys, accounts or personal documents. Start in a fresh project directory to keep the demo history separate from your own bills.

For a second intake path, drop **samplebroadbandbill.pdf** onto **Test Bill PDF**. Uploaded bills use a separate SQLite history. Opening the HTML file directly runs a simulated UI preview. Use the Uvicorn dashboard for judging.

[Architecture and permissions](AGENT.md) · [Safety and Kill Switch](SAFETY.md) · [Verified results and traces](tests/VERIFICATION.md)

## Sandbox mode with zero keys

Leave <code>.env</code> absent or leave credentials blank. Mock Gmail always uses local extraction and bundled prices. The file and live mailbox paths can attempt keyless online pricing and fall back to bundled prices. The trace labels those entries <code>sandbox_fallback</code>.

To run from the terminal, use your virtual environment's Python in place of <code>python</code> if needed.

~~~bash
python -m src.agent --pdf-file samplebroadbandbill.pdf --no-llm-fallback --local-actions-only
python -m pytest
~~~

Calendar reminders go to <code>reminders/</code>. Run traces go to <code>traces/</code>. Replay a trace by substituting its actual filename in this command.

~~~bash
python -m src.audit replay traces/run_YYYYMMDD_HHMMSS_id.jsonl
~~~

## Live setup

Copy <code>.env.example</code> to <code>.env</code> using <code>Copy-Item .env.example .env</code> on Windows or <code>cp .env.example .env</code> on macOS/Linux. Keep <code>.env</code> local. Restart Uvicorn after editing it.

### Gemini 3.5 Flash-Lite

Create an API key in [Google AI Studio](https://aistudio.google.com/api-keys), then put it in <code>LLM_API_KEY</code> and set <code>LLM_MODEL=gemini-3.5-flash-lite</code>.

For live inputs, Gemini can receive sanitized invoice text and, for vision transcription, the original image or scanned PDF. Its key needs access to the configured model. Eligible free-tier access is sufficient within provider quotas. Billing is optional for the judge run.

### Telegram

1. Create a dedicated bot with [@BotFather](https://t.me/BotFather) and put its token in <code>TELEGRAM_BOT_TOKEN</code> in <code>.env</code>.
2. Open a private chat with the bot and send <code>/start</code>. Before starting BillGuard, run this command with your virtual environment's Python. It prints private chat IDs from the bot's pending messages.

   ~~~bash
   python -c "import os,httpx; from dotenv import load_dotenv; load_dotenv('.env'); t=os.environ['TELEGRAM_BOT_TOKEN']; r=httpx.post('https://api.telegram.org/bot'+t+'/getUpdates',json={'allowed_updates':['message']},timeout=10); print([m['chat']['id'] for u in r.json().get('result',[]) if (m:=u.get('message')) and m['chat']['type']=='private'])"
   ~~~

3. Set <code>TELEGRAM_CHAT_ID</code> to your numeric ID and start the dashboard. Use one BillGuard server per bot token. Telegram polling runs while that server is up. If this bot already uses a webhook, remove it before enabling polling. [Telegram Bot API](https://core.telegram.org/bots/api#getupdates)

Forward a PDF **as a file** (up to 15 MiB) or paste bill text. BillGuard stores live Telegram bills in the same ledger as Gmail bills and replies with anomalies, plan links, security warnings, and any calendar reminder.

- <code>/status</code> shows monthly and annual totals per currency.
- <code>/kill</code> stops the active run, including one started in the dashboard.
- While another run is active, the bot asks you to retry after it finishes.

For local extraction, pasted text works best with labeled fields and ISO dates.

~~~text
Vendor: Example Fiber
Plan Name: Home Broadband
Billing Cycle: Monthly
Total Due: INR 599.00
Renewal Date: 2026-12-15
~~~

### Gmail and pricing

Use a dedicated Gmail inbox with 2-Step Verification and a [Google App Password](https://support.google.com/accounts/answer/185833). Set <code>IMAP_HOST=imap.gmail.com</code>, <code>IMAP_USER</code>, and <code>IMAP_APP_PASSWORD</code>, then click **Run Gmail Watchdog Now**. BillGuard reads unread messages without marking them read and skips Message-IDs already in the ledger.

Set <code>BILLGUARD_VENDOR_CONTACTS</code> to a JSON object mapping known vendors to approved support addresses. Drafts wait in **Pending Approvals**. Approving a draft exports a ready-to-review <code>.eml</code> in <code>drafts/</code>. When Gmail credentials and the configured vendor address match, it also tries Gmail Drafts. Check the local draft and trace before retrying elsewhere after an interrupted provider call. An optional Keenable account with Search API access enables authenticated pricing through <code>KEENABLE_API_KEY</code>. Without a key, BillGuard tries DDGS and public Keenable search before using the bundled data.

## Hands-free intake and approvals

With Uvicorn running, copy a bill into <code>incoming_bills/</code>. The watcher checks the folder about every 20 seconds, processes supported PDFs, EMLs, images, text, HTML, and CSV, and moves successful bills into <code>incoming_bills/processed/</code>. Images and scanned PDFs need a Gemini key. A configured Gmail inbox is also checked when the watcher is idle.

Open **Budget Rules** to adjust the INR monthly spending cap, hike percentage, trial window, and minimum annual savings. **Pending Approvals** holds dispute drafts, unknown-vendor bills, and proposals for review. Rejecting an item leaves an audit event. The **Kill Switch** cancels active work and persists the pause across restarts. The dashboard, CLI, and Telegram reject new bill runs while paused. Resume from the dashboard or with <code>/resume</code> in the authorized Telegram chat.

## Estimated run cost

Local extraction costs **$0 in LLM usage**. Eligible Gemini free-tier usage is free within Google's quotas. For paid Gemini 3.5 Flash-Lite, 600 input and 150 output tokens would cost about **$0.00056 per bill**, or **$0.00555 for ten**. The dashboard estimates cost from token usage at standard paid rates, with a code-enforced **$0.25 LLM cap** and **10-email limit** per run. Authenticated search charges depend on your search account and are separate. [Google Gemini API pricing](https://aistudio.google.com/docs/pricing#gemini-3.5-flash-lite)


## Review outcomes and Trap Pack

BillGuard puts recognized tariff tables, statement audits, inconsistent bills, and recognized call transcripts into **Pending Approvals**. Acknowledging a review records the decision. Tariff proposals, call notes, and cancellation drafts without a verified recipient are review-only. A bill already stored in the ledger can resume unfinished local follow-ups without creating a second bill. Notifications are attempted once when provider delivery is uncertain.

Run the official fixture suite from the project directory.

~~~bash
python tests/run_trap_pack.py --trap-pack-dir ../agentware-trap-pack
python -m src.audit verify path/to/trace.jsonl
~~~

The synthetic suite runs the two challenge archives with local extraction and an intercepted Gemini adapter.
It uses a fixed date for free-trial checks and runs without a .env file.

~~~bash
python tests/run_synthetic_traps.py /path/to/trap-pack-synth-1.zip /path/to/trap-pack-synth-2.zip
~~~

[Recorded synthetic results](tests/trap-pack/SYNTHETIC-RESULTS.md)

The official fixture run checks observable Life Admin outcomes and uses mocked outbound adapters. The other tracks are intake scope checks. [Fixture results](tests/trap-pack/RESULTS.md)
