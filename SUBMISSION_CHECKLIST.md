# Agentware 2026 — Final Submission Checklist (Due Mon, Nov 30 · 11:30 PM IST)

## Disqualification Guardrails
- [ ] All commits in the public repository are timestamped **after** kickoff (Nov 27, 2026 · 18:00 UTC / 11:30 PM IST).
- [ ] Zero real API keys, Gmail App Passwords, webhook URLs, or `.env` files anywhere in git history.
- [ ] Open-source OSI `LICENSE` file (`MIT` or `Apache-2.0`) committed at repo root.
- [ ] Zero third-party ToS violations (no scraping bot-blocked sites; uses Gmail IMAP App Password + Keenable Search API).

## Required Repository Files
- [ ] `README.md` — clear setup tested in a fresh folder taking **under 15 minutes**, plus estimated API cost per run.
- [ ] `AGENT.md` — model, stack, tools, scoped permissions, and Track 2 declaration.
- [ ] `SAFETY.md` — exact file/function paths for all 4 code-enforced safety bonuses (not prompt-only).
- [ ] `.env.example` — every required/optional environment variable documented cleanly.
- [ ] `.agentware.toml` — Track 2 (`T2`) metadata and one-line pitch.
- [ ] `traces/` — real committed end-to-end unattended run trace + Kill Switch trace.
- [ ] `tests/` — passing `pytest` policy tests and recorded outcomes from the official Trap Pack. [Fixture results](tests/trap-pack/RESULTS.md)

## Demo & Bonus Opportunities
- [ ] Unattended **3-minute max** video uploaded and linked (continuous trigger-to-result run + Trap Pack block + Kill Switch).
- [ ] All 4 Safety Bonuses verified (+4 points + eligible for **$100 Best Kill Switch** prize).
- [ ] Save one genuine debugging near-miss trace for ***The Near Miss*** side quest ($100 × 3 winners, due **Dec 7, 11:30 PM IST**).

Source: https://agentwarehack.com/
