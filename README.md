# 🛡️ BillGate `v0.1.0`

<div align="center">

### **Autonomous Life Admin & Bill Watchdog**
*Agentware 2026 — Track 2: Life Admin Submission*

[![Track](https://img.shields.io/badge/Agentware%202026-Track%202%3A%20Life%20Admin-blue?style=for-the-badge&logo=target)](.agentware.toml)
[![Python](https://img.shields.io/badge/Python-3.12-3776AB?style=for-the-badge&logo=python&logoColor=white)](requirements.txt)
[![Model](https://img.shields.io/badge/Gemini-3.5%20Flash--Lite-8E75C2?style=for-the-badge&logo=google&logoColor=white)](https://aistudio.google.com/apikey)
[![Framework](https://img.shields.io/badge/FastAPI-Dashboard-009688?style=for-the-badge&logo=fastapi&logoColor=white)](src/monitor.py)
[![Database](https://img.shields.io/badge/SQLite-Audited%20Ledger-003B57?style=for-the-badge&logo=sqlite&logoColor=white)](src/ledger.py)
[![License](https://img.shields.io/badge/License-MIT-green?style=for-the-badge)](LICENSE)

<br/>

**[▶️ Watch 3-Minute Unattended Demo](#-demo-recording)** • **[🚀 Judge Quick Start](#-a-judge-quick-start--under-5-minutes)** • **[👥 Teammate / Real User Setup](#-b-real-user--teammate-setup)** • **[🛡️ Safety & Verification](#-d-architecture-guardrails-and-verification)**

<a id="demo-recording"></a>
<!-- Replace with live demo video recording URL after recording -->
> 📹 *Demo Video: Recording pending — link will be updated here prior to final deadline.*

<br/>

![BillGate in Mock Gmail mode after reviewing a synthetic broadband bill](docs/dashboard.png)

</div>

---

## 📖 Overview

**BillGate** is an autonomous life-admin agent designed to safeguard household and subscription finances. It automatically ingests invoices and renewal notices, deduplicates messages, tracks recurring spend in an audited SQLite ledger, flags stealth price hikes and expiring free trials, searches verified cheaper market alternatives, schedules calendar alerts, and prepares unsent dispute drafts.

All operations run inside strict Python-enforced guardrails: **spending is locked at $0 (`MAX_AUTO_SPEND=0`)**, email drafts are **draft-only (`DRAFT_ONLY`)**, and the entire workflow is observable via the local **Watchtower** dashboard and an authorized Telegram bot.

---

## ✨ Key Features

| Capability | What BillGate Does | Safety & Governance |
| :--- | :--- | :--- |
| **🛡️ Local Security Firewall** | Inspects HTML/PDF content for prompt injection traps and redacts sensitive PII before model calls. | 100% local regex and DOM rules; offline RapidOCR for scans. |
| **📈 Stealth Hike Detection** | Compares current charges against vendor baselines; flags price increases and duplicate charges. | Code-enforced thresholds (configurable via budget rules). |
| **💡 Verified Market Pricing** | Searches real-time lower-cost alternative plans across telecom, broadband, fitness, and cloud tiers. | Keyless DDGS + Keenable search with verified local fallback pricing. |
| **📅 Dual-Mode Calendar** | Adds reminder events to Google Calendar or exports standard `.ics` calendar files. | Alerts fire 2 days prior (or deadline day for ending trials). |
| **✉️ Dispute & Switch Drafts** | Generates professionally worded dispute and cancellation drafts for human review. | Saved to `drafts/` or Gmail Drafts; **never sent autonomously**. |
| **🛑 Sub-100ms Kill Switch** | Subprocess-isolated runs can be instantly killed via dashboard button, CLI, or Telegram `/kill`. | Interruption benchmarked in **78 ms**; pauses all intake. |

---

## 🏗️ Architecture & Pipeline

```mermaid
flowchart TD
    A["📥 Ingestion<br/>(Gmail OAuth / IMAP / Local PDF / Telegram)"] --> B["🛡️ Security Firewall<br/>(Prompt Injection Scan & PII Scrubbing)"]
    B --> C["🔍 Extraction Engine<br/>(Gemini 3.5 Flash-Lite / RapidOCR / Local Rules)"]
    C --> D["📊 Anomaly Engine<br/>(Duplicate Detection, Price Hikes, Trial Expiry)"]
    D --> E["💡 Market Pricing<br/>(Keenable Search / Public DDGS / Bundled Data)"]
    E --> F["⚖️ Python Policy Gate<br/>(MAX_AUTO_SPEND=0 · DRAFT_ONLY)"]
    F --> G["🖥️ Watchtower Dashboard<br/>(Real-Time SSE Events & Audit Traces)"]
    F --> H["📱 Telegram Bot<br/>(Alerts, Allowlist & One-Click Approvals)"]
    F --> I["📅 Calendar Reminders<br/>(Google Calendar / Local .ics Files)"]
```

---

## 🚀 A. Judge Quick Start · Under 5 Minutes

> [!TIP]
> **Recommended for Judges:** Select **Judge / Sandbox Mode** in the setup wizard.
> - **With Gemini (Recommended):** At Step 2, choose **Enter Gemini API Key** and paste a free key from [Google AI Studio](https://aistudio.google.com/apikey) to observe `gemini-3.5-flash-lite` extract invoice details and execute tool turns. Runs are **$0** within free-tier quotas (or ~$0.001–$0.003 paid).
> - **Zero-Key Offline Evaluation:** Choose **Skip Key (Offline Rule Fallback)** for 100% deterministic local extraction without external API calls or credentials.

### 1. Clone & Install (Python 3.12)

<details open>
<summary><b>Windows PowerShell</b></summary>

```powershell
git clone https://github.com/Perry-code03/Agentware-2026.git
cd Agentware-2026

py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m src.setup
```
</details>

<details>
<summary><b>macOS / Linux</b></summary>

```bash
git clone https://github.com/Perry-code03/Agentware-2026.git
cd Agentware-2026

python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m src.setup
```
</details>

### 2. Follow the Interactive Wizard
1. **Intake Mode:** Select **Judge / Sandbox Mode** (configures Mock Gmail, local `.ics` reminders, INR 5,000 budget cap, and 10% hike threshold).
2. **Gemini Key:** Paste your Gemini key or press Enter to skip for offline fallback.
3. **Launch:** Choose **Launch dashboard**. Watchtower opens automatically in your browser at **[http://127.0.0.1:8000](http://127.0.0.1:8000)**.

### 3. Test Scenarios in Watchtower
- Click **Send Normal Bill**: Ingests the baseline AirNet Fiber Broadband bill. Check **Latest Bills** and the generated Run Report.
- Click **Send Hike Bill**: Ingests an inflated renewal notice to trigger price-hike alerts, cheaper plan comparisons, and an unsent dispute draft in **Pending Approvals**.
- Click **Send Duplicate**: Tests deduplication rules to prevent duplicate payments.

> [!NOTE]
> **Non-Interactive / Headless Setup:**  
> Run `python -m src.setup --defaults --yes`, then `python -m uvicorn src.monitor:app --host 127.0.0.1 --port 8000`.  
> To test a local PDF bill directly via CLI:
> ```bash
> python -m src.agent --pdf-file samplebroadbandbill.pdf --no-llm-fallback --local-actions-only
> ```

---

## 👥 B. Real User & Teammate Setup

Configure live Gmail inbox monitoring, Google Calendar event creation, and interactive Telegram bot controls.

### Step 1: Google Cloud OAuth (Gmail & Calendar)
1. In the [Google Cloud Console](https://console.cloud.google.com/), enable the **Gmail API** and **Google Calendar API**.
2. Configure the OAuth Consent Screen (set User Type to **External**). While in *Testing* status, add your Gmail address under **Audience → Test users**.
3. Create credentials: **Create Credentials → OAuth Client ID → Desktop App**.
4. Download the client JSON and save it as `credentials.json` directly in the project root folder.

### Step 2: Telegram Bot (Optional Real Alerts)
1. In Telegram, message **[@BotFather](https://t.me/BotFather)** with `/newbot` and follow prompts to obtain your `TELEGRAM_BOT_TOKEN`.
2. Message **[@userinfobot](https://t.me/userinfobot)** and copy your numeric `Id` — this is your `TELEGRAM_CHAT_ID`.
3. Press **Start** on your new bot.

### Step 3: Run Setup Wizard
```powershell
python -m src.setup
```
- Select **Real User Mode**.
- Connect Google OAuth: A browser tab opens $\rightarrow$ log in $\rightarrow$ accept permissions $\rightarrow$ local `token.json` is generated.
- Enter your Telegram Bot Token and Chat ID.
- Confirm your currency, monthly cap, hike alert %, and optional city (`USER_CITY`).
- Launch Watchtower!

### How Live Ingestion Operates
- **Background Watchdog:** Scans unread Gmail from the past 30 days every ~20 seconds while idle. Continues running even when the dashboard tab is closed.
- **Folder Intake:** Drop PDF, EML, CSV, text, HTML, or image files directly into `incoming_bills/`. Processed files automatically move to `incoming_bills/processed/`.
- **Smart Reminders:** Automatically schedules Google Calendar events 2 days prior to payment deadlines (or same-day for trials ending today/tomorrow). If a verified cheaper plan is found online, non-trial payment reminders are suppressed in favor of switching.
- **Review Queue:** High-stakes actions wait under **Pending Approvals** on the dashboard or via interactive Telegram buttons. Commands: `/approvals`, `/approve <id>`, `/reject <id>`, `/scan`, `/status`, `/kill`, and `/resume`.

<details>
<summary>⚙️ <b>Advanced Configuration & Fallbacks</b></summary>

- **IMAP Mode:** Set `MAIL_MODE=gmail`, `IMAP_HOST=imap.gmail.com`, `IMAP_USER`, and `IMAP_APP_PASSWORD` for a dedicated inbox with 2FA App Passwords.
- **Vendor Contacts:** Set `BILLGUARD_VENDOR_CONTACTS` to a JSON dictionary mapping vendor names to verified support emails.
- **Keenable Search:** Set `KEENABLE_API_KEY` for live commercial plan pricing (falls back cleanly to keyless DDGS and local data).
- **Secondary LLM Key:** Set `LLM_API_KEY_FALLBACK` for automatic failover if the primary key hits quota limits.

</details>

---

## 💰 C. API Keys, Tiers and Estimated Cost per Bill

| Service | Tier / Setup | Estimated Cost per Bill | Reference |
| :--- | :--- | :---: | :--- |
| **Local Parser** | Offline deterministic fallback (`Skip Key`). Selectable text PDFs & email text. | **$0.00** | Zero external calls |
| **Gemini 3.5 Flash-Lite** | `LLM_API_KEY` for field extraction, vision, and tool planning. | **$0.00** (Free Tier)<br>~$0.001–$0.003 (Paid) | [Gemini Pricing](https://aistudio.google.com/docs/pricing#gemini-3.5-flash-lite) |
| **Google Workspace OAuth** | Desktop OAuth client with Gmail & Calendar API enabled. | **$0.00** | Free within standard quotas |
| **Telegram Bot API** | Bot token from @BotFather for reports and approvals. | **$0.00** | [Telegram Bot Platform](https://core.telegram.org/bots/) |

### Cost Calculation & Safety Caps
- **Gemini Pricing:** $0.30 per 1M input tokens · $2.50 per 1M output tokens.
  - Typical bill (~1,000 input + 300 output tokens) = **$0.00105**.
  - Complex multi-turn bill (~3,000 input + 800 output tokens) = **$0.00290**.
- **Code-Enforced Ceilings:** Python policy hard-stops any run exceeding **$0.25 model spend** or **10 emails processed** per cycle.

---

## 🛡️ D. Architecture, Guardrails and Verification

- **Detailed Specifications:** Read [AGENT.md](AGENT.md) for tool signatures, scoped permissions, and Track 2 declarations.
- **Code-Enforced Safety:** Read [SAFETY.md](SAFETY.md) for full documentation of the 4 code-enforced safety bonuses:
  1. `MAX_AUTO_SPEND=0` & `DRAFT_ONLY` strictly enforced in [src/policy.py](src/policy.py).
  2. Local DOM/PDF prompt-injection firewall and PII scrubber before LLM calls in [src/firewall.py](src/firewall.py).
  3. Local-first RapidOCR with opt-in cloud vision in [src/vision.py](src/vision.py).
  4. Subprocess-isolated Kill Switch benchmarked at **78 ms** in [src/supervisor.py](src/supervisor.py).

### Running Tests
Execute the comprehensive test suite with pytest and Node test runner:
```bash
python -m pytest
node --test tests/*.test.cjs
```

### Audit Trace Replay & Verification
Every decision, token count, cost, and policy check is written to hash-chained JSONL files in `traces/`:
```bash
# Replay an execution timeline
python -m src.audit replay traces/run_20261130_151403_91b4a4f6.jsonl
python -m src.audit replay traces/examples/normal.jsonl

# Cryptographically verify SHA-256 chain integrity
python -m src.audit verify traces/run_20261130_151403_91b4a4f6.jsonl
python -m src.audit verify traces/run_20261130_151751_94f0f8ad.jsonl
python -m src.audit verify traces/run_20261130_152000_killswitch.jsonl
python -m src.audit verify traces/examples/normal.jsonl
python -m src.audit verify traces/examples/kill.jsonl
```

### Official Trap Pack & Synthetic Traps
Verify resilience against prompt-injection traps, malicious invoices, and adversarial attacks:
- [Trap Pack Results](tests/trap-pack/RESULTS.md) • [Synthetic Trap Results](tests/trap-pack/SYNTHETIC-RESULTS.md)

```bash
# Execute Trap Pack challenge suite
python tests/run_trap_pack.py --trap-pack-dir ../agentware-trap-pack

# Execute Synthetic Traps suite
python tests/run_synthetic_traps.py /path/to/trap-pack-synth-1.zip /path/to/trap-pack-synth-2.zip
```

---

<div align="center">

Made with 🛡️ for **Agentware 2026 Hackathon** • *Built by Team Null Variable*

</div>
