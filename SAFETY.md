# BillGate v0.1.0 safety and privacy

## What reaches an external model

BillGate sanitizes email text and readable PDF text locally before sending invoice text to an LLM. For image uploads and scanned PDFs, BillGate first tries local RapidOCR (`rapidocr-onnxruntime`, plus `pypdfium2` for PDFs). The standard install includes the CPU OCR runtime. OCR libraries load only when processing a scan. Local OCR accepts PDFs of up to ten pages and requires usable text on every page. The firewall checks the transcript before extraction, and Gemini text requests use the existing outbound scrubber. The scrubber covers recognized secrets and markers; ordinary personal details may remain in the text.

If OCR is unavailable, unreadable, or low-confidence, the default `ALLOW_CLOUD_VISION=false` records `cloud_vision_blocked_by_policy` and queues the scan for human review. Only an explicit `ALLOW_CLOUD_VISION=true` with Gemini enabled permits the original file to leave the device for transcription. Google can then see everything visible in the file. The returned text passes through the same firewall.

With Gemini extraction disabled, the local parser handles text and selectable-text PDFs. The firewall strips hidden HTML and flags known instruction patterns. Sanitization is for untrusted instructions. Visible personal details may still appear in sanitized invoice text. [Input firewall](src/firewall.py) · [Extraction](src/extraction.py)

## Controls enforced by the application

| Control | Behavior | Implementation |
| --- | --- | --- |
| Spending, drafts and model limits | `MAX_AUTO_SPEND=0` and `DRAFT_ONLY` block payments, subscription changes and automatic email sends. Email actions create unsent drafts. Vendor-address checks and human approval gate mailbox drafts. The model budget is $0.25 and the intake limit is ten emails per run. | `PolicyEngine.check_action`, `PolicyEngine.check_cost` in [policy.py](src/policy.py) |
| Live monitoring | The dashboard streams state transitions, tool decisions, token counts and estimated cost while the worker runs. | `_stream` in [monitor.py](src/monitor.py) |
| Kill Switch | The dashboard or an authorized Telegram chat can stop an active worker and pause intake. A local `kill.flag` also blocks work. The published OCR run stopped in 26.1 ms. Actual latency varies. [Kill trace](traces/examples/kill.jsonl) Interrupted bill runs record `KILLED_BY_USER`. | `RunSupervisor.stop_current` and `_log_kill` in [supervisor.py](src/supervisor.py) |
| Audit history | Each JSONL event includes the previous event's hash. Replay shows the timeline and verification checks chain integrity. Runtime traces and reset archives can contain bill details and stay local. | `Trace.append` and `verify` in [audit.py](src/audit.py) |

Local `.ics` and connected Google Calendar use the same deadline rule. A trial gets a cancellation reminder. A regular bill gets a payment reminder when it has a positive balance, a known due date and no cheaper online plan. A cheaper bundled fallback alone keeps the reminder eligible. Skipped online-plan reminders are recorded in the audit trail and the Run Report.

The configured private Telegram chat can approve or dismiss a pending action and receive a confirmation. The CLI flag `--local-actions-only` keeps eligible actions local and records skipped Telegram reports in the audit trail. [Telegram approvals](src/telegram_approvals.py) · [Safety specification](docs/SAFETY_SPEC.md)
