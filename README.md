# BillGate v0.1.0

**Agentware 2026 — Track 2: Life Admin**

[Watch 3-Minute Unattended Demo](#demo-recording) · Recording pending. <!-- Replace the anchor with the video URL after recording. -->
<a id="demo-recording"></a>

BillGate reads invoices and renewal notices, tracks recurring costs in SQLite, flags price hikes, duplicate charges and expiring trials, and compares cheaper plans. The Watchtower dashboard shows each decision as it happens. BillGate can prepare an email draft or schedule a reminder. Spending is locked at zero.

## A. Judge quick start · under 5 minutes

> **Recommended for judges.** During `python -m src.setup`, select **Judge / Sandbox Mode**. At Step 2, choose **Enter Gemini API Key (Recommended)** and paste a free key to see Gemini 3.5 Flash-Lite extract invoice details and call tools. Eligible runs are free within the free-tier quota. A typical paid text run costs about **$0.001–$0.003**. [Get a Gemini key at aistudio.google.com](https://aistudio.google.com/apikey)
>
> For offline evaluation with zero credentials, choose **Skip Key (Offline Rule Fallback)**. BillGate uses deterministic rules to extract bills from email text and PDFs with selectable text.

Start with Git and Python **3.12** installed. The first setup downloads Python packages. In Windows PowerShell, run the following commands.

~~~powershell
git clone https://github.com/Perry-code03/Agentware-2026.git
cd Agentware-2026
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m src.setup
~~~

On macOS or Linux, use the same clone command, then run the following in the project directory.

~~~bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m src.setup
~~~

1. Complete the sandbox wizard. Both Gemini choices use Mock Gmail, local `.ics` reminders, and a default INR 5,000 monthly budget with a 10% hike threshold.
2. Select **Launch dashboard**. Watchtower opens in your browser when the server is ready. [Open the local dashboard](http://127.0.0.1:8000)
3. Click **Send Normal Bill**. Look for the AirNet Fiber Broadband row in **Latest Bills** and its Run Report. Click **Send Hike Bill** to compare the next invoice against that baseline, or **Send Duplicate** to replay the original.

For a non-interactive setup, run `python -m src.setup --defaults --yes`, then `python -m uvicorn src.monitor:app --host 127.0.0.1 --port 8000`. Use `--defaults` alone to choose the sandbox Gemini setting, or `--no-launch` to save an interactive configuration and exit. Saving sandbox mode or choosing **Skip Telegram** clears the saved bot token and chat ID.

You can also upload `samplebroadbandbill.pdf` in Watchtower. Uploads use a separate ledger and appear in the dashboard. To process the sample from the CLI with local extraction and actions, run the following command.

~~~bash
python -m src.agent --pdf-file samplebroadbandbill.pdf --no-llm-fallback --local-actions-only
~~~

## B. Real user / teammate setup · Gmail, Google Calendar and Telegram

Use the same virtual environment and installation commands as in section A. Each teammate authorizes their own Google account on their own machine.

1. In your Google Cloud project, enable the **Gmail API** and **Google Calendar API**. Configure the OAuth consent screen. While the app is in Testing, add **each teammate’s Gmail address** under **Google Auth Platform → Audience → Test users**. [Google desktop OAuth setup](https://developers.google.com/workspace/gmail/api/quickstart/python)
2. Create a **Desktop app** OAuth client and save its downloaded JSON as `credentials.json` in the repository root, alongside `README.md`.
3. Run `python -m src.setup` and select **Real User Mode**. Enter or skip a Gemini key, then select **Connect Google OAuth**. Approve Gmail and Calendar access in the browser. The wizard saves that account’s grant locally in `token.json`. Skipping Google selects Mock Gmail and local calendar files. To repeat authorization, run `python -m src.google_sync --auth`.
4. For optional Telegram alerts and approvals, create a bot with `/newbot` in **@BotFather**, find your numeric private chat ID with **@userinfobot**, and send `/start` to your new bot. Choose **Configure Telegram** and enter its token and your chat ID. Use one running dashboard per token. [BotFather](https://t.me/BotFather) · [Telegram Bot API](https://core.telegram.org/bots/api#getupdates)
5. Enter your currency, monthly cap, hike threshold and optional city (`USER_CITY`), then launch the dashboard. The wizard writes `.env` and the ledger preferences. The credential files belong on the machine running BillGate. For manual configuration, use the template. [Environment settings](.env.example)

With Real Gmail selected and OAuth connected, the server checks unread Gmail from the last 30 days about every 20 seconds while idle. It continues when the browser tab is closed. Large scans resume across polls. You can also drop a supported PDF, EML, image, text, HTML, or CSV file into `incoming_bills/`. Successful folder imports move to `incoming_bills/processed/`.

**Calendar and approvals.** Local `.ics` downloads and connected Google Calendar share one rule. An eligible bill with a known due date gets a payment reminder unless BillGate finds a cheaper online plan. Trials keep their cancellation reminder even when a cheaper plan exists. Reminders normally fire two days before the deadline. A trial ending today or tomorrow gets its reminder on the deadline. Review held actions in **Pending Approvals** or your authorized Telegram chat. Use **Approve & Create Draft** or **Dismiss**, or the commands `/approvals`, `/approve ID`, and `/reject ID`. The approval creates an unsent draft.

<details>
<summary>Additional inbox, vendor and search settings</summary>

- Telegram also accepts pasted bill text and supported bill files up to 15 MiB. A labeled vendor, amount, and ISO due date work well for local text extraction. Use `/scan`, `/status`, `/kill`, and `/resume` to operate Watchtower from the authorized private chat.
- For IMAP, set `MAIL_MODE=gmail`, `IMAP_HOST=imap.gmail.com`, `IMAP_USER`, and an `IMAP_APP_PASSWORD` for a dedicated inbox with two-step verification. BillGate leaves messages unread and skips processed message IDs. [Google App Passwords](https://support.google.com/accounts/answer/185833)
- `BILLGUARD_VENDOR_CONTACTS` maps vendor names to verified support addresses. Approval exports a reviewable `.eml` in `drafts/` and can also save to Gmail Drafts. Check the local draft and trace after an interrupted provider call.
- `KEENABLE_API_KEY` enables authenticated search. Without it, BillGate can try public search and then the bundled prices labeled `sandbox_fallback`.
- `LLM_API_KEY_FALLBACK` can supply a second Gemini key when the primary is absent, rejected, or rate-limited. With both keys blank, text extraction stays local. Set `MOCK_MAIL_USE_GEMINI=false` for local extraction in mock mode. Restart the dashboard after editing `.env`.

</details>

## C. API keys, tiers and estimated cost per bill

| Service | Setup and tier | Estimated cost per bill |
| --- | --- | --- |
| Local parser | Offline fallback with **Skip Key**. Supports email text and PDFs with selectable text. | **$0** model usage. |
| Gemini API · `gemini-3.5-flash-lite` | Optional `LLM_API_KEY` for extraction, planning and opt-in cloud Vision. Eligible free-tier usage is free within Google’s quota. | **$0** within the free tier. About **$0.001–$0.003** for the example paid text workloads below. [Gemini pricing](https://aistudio.google.com/docs/pricing#gemini-3.5-flash-lite) |
| Google OAuth · Gmail and Calendar | Optional Desktop OAuth client and consent. Standard-tier API access is free within the published quotas. | **$0** for this integration within standard quotas. [Workspace API tiers](https://developers.google.com/workspace/guides/quota-usage-tiers) |
| Telegram Bot | Optional bot token and private chat ID. The standard Bot Platform is free. | **$0** for ordinary reports and callbacks. [Telegram Bot Platform](https://core.telegram.org/bots/) |

The dashboard estimates Gemini cost from total tokens across a run. At $0.30 per million input tokens and $2.50 per million output tokens, 1,000 input plus 300 output tokens cost $0.00105. A bill using 3,000 input plus 800 output tokens costs $0.00290. OCR, planning turns and bill length can change the total. Python enforces a **$0.25 model-cost ceiling** and **10-email limit** per run. Authenticated search charges depend on the search account. [Google AI Studio keys](https://aistudio.google.com/api-keys) · [Gemini pricing](https://aistudio.google.com/docs/pricing#gemini-3.5-flash-lite)

## D. Architecture, guardrails and verification

- Follow a bill from intake through the local firewall, extraction, ledger checks, plan comparison, policy decisions, and the report. [Agent architecture and tools](AGENT.md)
- Review spending and draft limits, approval boundaries, and the Kill Switch. Text emails and readable PDFs are sanitized locally before LLM extraction. Images and scanned PDFs use RapidOCR locally. The firewall checks the transcript for prompt injection, and the outbound scrubber redacts recognized sensitive patterns before text-only Gemini extraction. Other personal details can remain. If it cannot produce usable text, the default is Pending Human Approval. Set `ALLOW_CLOUD_VISION=true` in `.env` only if you consent to sending the original scan and its visible personal details to Gemini. [Safety controls](SAFETY.md)
- Python enforces `MAX_AUTO_SPEND=0` and `DRAFT_ONLY`. The subprocess Kill Switch recorded 78 ms in one local run; timing varies by machine and workload. Inspect hash-chained JSONL runs under **Audit Traces** or open the published fixture examples. Runtime JSONL and reset archives stay local. [Trace directory and examples](traces/)

Run the tests from the project root with the virtual environment active.

~~~bash
python -m pytest
~~~

Use a real local filename in place of the example below to replay a timeline or verify its SHA-256 chain.

~~~bash
python -m src.audit replay traces/run_YYYYMMDD_HHMMSS_id.jsonl
python -m src.audit verify traces/run_YYYYMMDD_HHMMSS_id.jsonl
~~~

### Review outcomes and Trap Pack fixtures

Recognized tariff proposals, statement audits, inconsistent bills, and call transcripts enter **Pending Approvals**. Acknowledging a review records the decision. Drafts without a verified recipient remain review-only. A stored bill can resume unfinished local follow-ups without a second ledger entry.

The fixture suite checks Life Admin outcomes using mocked outbound adapters. The synthetic suite uses a fixed date and an intercepted Gemini adapter. Supply your own fixture directory or challenge archives for these commands. [Fixture results](tests/trap-pack/RESULTS.md) · [Synthetic results](tests/trap-pack/SYNTHETIC-RESULTS.md)

~~~bash
python tests/run_trap_pack.py --trap-pack-dir ../agentware-trap-pack
python tests/run_synthetic_traps.py /path/to/trap-pack-synth-1.zip /path/to/trap-pack-synth-2.zip
~~~
