# BillGuard agent

**Track 2 · Life Admin.** A renewal notice enters a watched mailbox or folder. BillGuard checks the invoice against its visible source and billing history, compares cheaper plans, creates a calendar reminder when it has a deadline, and prepares a draft or a sandbox switch form for human review.

| Step | Implementation and permissions |
| --- | --- |
| Trigger | The FastAPI server starts the folder and mailbox watcher. The default polling interval is 20 seconds. It checks a persistent pause before starting a supervised Python worker. Mock Gmail uses a local SQLite inbox. Real Gmail opens the inbox read-only and fetches unread messages by ID. |
| Read and verify | The worker scans text, HTML and attachments, checks recognized statements and tariff tables locally, and holds inconsistent bills for review. Before recording an extracted bill, it checks the vendor and a visible amount in the stated currency. |
| Decide | The ledger compares prior bills, applies user budget rules, and saves pending follow-ups. A restarted worker can finish a pending bill. Completed messages, skipped mail and saved reviews have durable dispositions. |
| Act | The worker writes SQLite reports and calendar files. It can stage a local switch form and queue an unsent email. Human approval exports the email. A configured live integration can append it to Gmail Drafts. The agent has no payment tool. |
| Monitor | The supervisor streams real worker events to the dashboard and writes hash-chained JSONL. The command-line replay reads the same events. |

**Models and external services.** Mock Gmail uses the Python parser and bundled reference prices. With live inputs, an optional Gemini API key enables the configured model for extraction, vision and bounded tool calls. The default model ID is `gemini-3.5-flash-lite`. Text requests pass through the egress scrubber. Vision sends the image or scanned document to the configured provider. Live pricing can use Keenable or DDGS. Live notifications use configured Discord or Telegram destinations.

**Limits.** Reference prices are dated estimates. A cheaper offer can differ in eligibility, service tier or taxes. The local parser works best with labeled amounts, currencies and ISO dates. Scanned documents need vision or a text copy. Use a fresh project directory for the judge demo because mock inbox runs and live inbox runs use the same local billing history. Dashboard uploads have a separate history.

[Judge setup](README.md) · [Safety controls](SAFETY.md) · [Verified runs](tests/VERIFICATION.md)
