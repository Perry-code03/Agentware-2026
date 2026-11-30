# BillGuard safety controls

| Brief criterion | Enforced behavior | Evidence |
| --- | --- | --- |
| Guardrails | The tool policy rejects payment and email sending. Gmail writes are limited to Drafts for a bound vendor recipient. Model calls have a projected cost ceiling of USD 0.25 per run and an intake limit of 10 messages. Local review holds cover inconsistent totals and unverified bills. Clearing stored records requires explicit confirmation at the HTTP endpoint. | [Policy](src/policy.py) · [Source checks](src/guardrails_nod.py) · [Operator resets](src/maintenance.py) · [Trap results](tests/trap-pack/RESULTS.md) |
| Live monitoring | The localhost dashboard consumes server-sent events with the current step, decision, tool results, tokens and estimated cost. The trace verifier reads and hashes the selected run on the server. Opening the HTML directly displays a labeled simulation. | [Monitor](src/monitor.py) · [Dashboard](src/dashboard.html) |
| Kill Switch | The dashboard pauses further intake, stops the active worker process group and cancels tracked approval or delivery tasks. The pause survives a server restart. Resume from the dashboard or authorized Telegram chat. A manually created kill.flag must also be removed. | [Supervisor](src/supervisor.py) · [Blocked connection trace](tests/evidence/kill.jsonl) |
| Audit trail | The worker records inputs by operation, decisions, warnings, tool outcomes and its final state. Each complete record links to its predecessor by SHA-256. Use the audit CLI to verify integrity and replay the sequence. | [Verifier and replay](src/audit.py) · [Unattended run](tests/evidence/unattended.jsonl) |

The stop test uses a real worker and a loopback server that deliberately stalls a connection. A provider can already have accepted a request by the time the operator stops the worker. Check its local draft and trace before retrying a delivery with an uncertain outcome. The SHA-256 chain detects broken links and record edits against the recorded chain. A trusted copy of a trace is needed to detect complete replacement.

Use a fresh directory and the SQLite mock mailbox for judging. Mock mail uses local price references and local extraction even when credentials are configured. A draft created from a mock message remains local after switching mailbox modes. The attached verification covers local execution and intercepted integrations. Live provider delivery depends on the team's own configuration.

[Verification record](tests/VERIFICATION.md)
