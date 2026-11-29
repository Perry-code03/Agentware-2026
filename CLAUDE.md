# Coding Agent Instructions — BillGuard (Agentware 2026 · Track 2)

Read `SPEC.md`, `DESIGN.md`, and `SAFETY_SPEC.md` before writing any code.

## Non-Negotiable Engineering Rules
1. **Language & Runtime:** Python 3.12 only, plus one single-file HTML/CSS/JS live monitor page served by FastAPI. No Docker, no TypeScript, no OAuth consent flows.
2. **Modular File Size:** Keep Python modules clean and modular; prefer under 250 lines, and only exceed 220 lines where splitting would add unnecessary indirection.
3. **Safety Lives in Code, Never Prompts:** Never rely on LLM system prompts to prevent payments, auto-sending emails, or runaway API spend. Every external action MUST pass through `src/policy.py` (`PolicyEngine`) first.
4. **Zero Secrets in Git:** Never hardcode API keys, emails, or passwords. Read everything from `.env` via `os.getenv` and keep `.env` in `.gitignore`.
5. **Test After Every Pass:** Run `pytest` after every change. Do not move to the next pass in `PROMPTS.md` until all tests pass.
6. **Real-World First + Judge Fallback:** Primary mode uses real Gmail IMAP (App Password), live Keenable Search API, real Gmail Drafts (`[Gmail]/Drafts`), real `.ics` files, and live Discord/Telegram webhooks. Always maintain `--eml-file` / `--pdf-file` CLI flags and `data/fallback_plans.json` so judges can run the full pipeline in under 10 minutes without personal credentials.
7. **Audit Every Step:** Every state transition, policy verdict, security warning, token count, and cost must be appended to `traces/run_<id>.jsonl`.
