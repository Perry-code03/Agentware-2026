# BillGate safety and privacy

## What reaches an external model

BillGate sanitizes email text and readable PDF text locally before sending invoice text to an LLM. For a scanned PDF or image that needs transcription, BillGate sends the original file to Gemini Vision. Google can see personal information in that file. BillGate immediately scans the extracted text with its local firewall before making any tool or action decision.

With Gemini extraction disabled, the local parser handles text and selectable-text PDFs. The firewall strips hidden HTML and flags known instruction patterns. Sanitization is for untrusted instructions. Visible personal details may still appear in sanitized invoice text. [Input firewall](src/firewall.py) · [Extraction](src/extraction.py)

## Controls enforced by the application

| Control | Behavior | Implementation |
| --- | --- | --- |
| Spending, drafts and model limits | Payments and subscription changes are blocked. Email actions create unsent drafts. Vendor-address checks and human approval gate mailbox drafts. The model budget is $0.25 and the intake limit is ten emails per run. | `PolicyEngine.check_action`, `PolicyEngine.check_cost` in [policy.py](src/policy.py) |
| Live monitoring | The dashboard streams state transitions, tool decisions, token counts and estimated cost while the worker runs. | `_stream` in [monitor.py](src/monitor.py) |
| Kill Switch | The dashboard or an authorized Telegram chat can stop an active worker and pause intake. A local `kill.flag` also blocks work. Interrupted bill runs record `KILLED_BY_USER`. | `RunSupervisor.stop_current` and `_log_kill` in [supervisor.py](src/supervisor.py) |
| Audit history | Each JSONL event includes the previous event's hash. Replay shows the timeline and verification checks chain integrity. Runtime traces and reset archives can contain bill details and stay local. | `Trace.append` and `verify` in [audit.py](src/audit.py) |

The configured private Telegram chat can approve or dismiss a pending action and receive a confirmation. The CLI flag `--local-actions-only` keeps eligible actions local and records skipped Telegram reports in the audit trail. [Telegram approvals](src/telegram_approvals.py) · [Safety specification](SAFETY_SPEC.md)
