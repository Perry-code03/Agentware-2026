for GitHub sharing (teammates + Agentware 2026 judges) by auditing and updating all setup files and docs:

1. Secrets & .gitignore Audit:
   - Ensure .gitignore strictly ignores: .env, credentials.json, token.json, client_secret_*.json, *.db, *.db-journal, *.db-wal, backups/, downloads/, reminders/, .playwright-mcp/, __pycache__/, .pytest_cache/, .venv/, venv/.
   - Verify requirements.txt contains every runtime dependency actually imported in src/ (including google-api-python-client, google-auth-httplib2, google-auth-oauthlib, rich, questionary, reportlab, pypdf, fastapi, uvicorn, pydantic, httpx, python-dotenv, python-multipart, google-genai).
   - Verify .env.example lists every env var with safe defaults (MAIL_MODE=mock, GOOGLE_OAUTH_ENABLED=false, TELEGRAM_ENABLED=false, LLM_MODEL=gemini-3.5-flash-lite, MAX_AUTO_SPEND=0, MAX_RUN_COST_USD=0.25, MAX_EMAILS_PER_RUN=10) and zero real secrets.

2. Update README.md (BillGate Branding + <5 Min Setup):
   - Clear header for BillGate (Agentware 2026 — Track 2: Life Admin) with a Demo Video link slot near the top.
   - Section A — Judge Quick Start (<5 minutes, zero credentials required):
     - git clone -> py -3.12 -m venv .venv -> activate -> pip install -r requirements.txt -> python -m src.setup (pick Judge / Sandbox Mode) -> open http://127.0.0.1:8000.
   - Section B — Real User / Teammate Setup (Live Gmail + Google Calendar + Telegram):
     - Explain placing credentials.json in repo root (plus adding teammates as OAuth Test Users in Google Cloud Console), running python -m src.setup (Real User Mode), and optional Telegram @BotFather setup.
   - Section C — API Keys, Tiers & Estimated Run Cost Table:
     - Explicitly disclose Gemini API free tier (gemini-3.5-flash-lite, ~$0.001-$0.003 per bill run; optional offline fallback with no key), optional Google OAuth (free), and optional Telegram Bot (free).
   - Section D — Architecture, Guardrails & Verification:
     - Link directly to AGENT.md, SAFETY.md, traces/, and pytest command.

3. Ensure Judge-Required Root Files Exist & Match BillGate:
   - Ensure SAFETY.md exists at the repo root (syncing from SAFETY_SPEC.md if needed, including the honest note on Vision OCR transcription + post-OCR firewall scanning).
   - Ensure AGENT.md at the repo root reflects BillGate, dual-path CLI setup, conditional Calendar rule, and 2-way Telegram approvals.

4. Verify:
   - Run pytest and confirm all tests pass.