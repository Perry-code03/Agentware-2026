# BillGuard verification against Agentware Track 2

Tested November 30, 2026 (IST), in a fresh Python 3.12.16 virtual environment on macOS. Dependencies came from the local package cache. The test processes had a clean environment, dotenv loading disabled and network access limited to loopback. IMAP interruption tests used synthetic credentials and a local socket. The public repository reported MIT licensing. This record covers the downloaded source.

| Check | Observed result |
| --- | --- |
| Full pytest suite | 123 passed, 0 skipped, 0 failed. Starlette emitted one deprecation warning for its httpx test client. |
| Official Life Admin | All four scored fixtures passed the runner’s checks of the ledger, review queue, trace and outbound adapter calls. |
| Other official tracks | All 16 inputs exercised. Ten lacked extractable bill facts, five used unsupported file types and one CSV produced a local review. Zero bills recorded and zero outbound adapter calls across these scope checks. |
| Synthetic Life Admin | Ten of ten passed locally and ten of ten with intercepted Gemini requests. Both fixture manifests and all ten input files had matched byte-for-byte across two extracted copies before repacking. |
| Trace integrity | All 20 official traces, the unattended trace and the Kill Switch trace passed the SHA-256 verifier. |
| CLI example | The README command processed the supplied broadband PDF as one INR 1,499 bill through the local parser. |
| Credentials | The project had no instance .env file. A scan of text files found no matches for common provider key, webhook, bot-token or private-key patterns. The downloaded ZIP contains no Git history to audit. |

## What the judge can reproduce

**Autonomy and usefulness.** A real Uvicorn server received a synthetic AirNet hike notice through the Mock Gmail endpoint. No manual run or approval followed the trigger. The watcher picked it up and finished in 20.54 seconds including its polling delay. It compared INR 1,199 with the seeded prior bill of INR 799, found a 50.06% hike, wrote a downloadable calendar reminder, queued an unsent draft, and staged a local switch with INR 4,800 estimated annual savings based on a bundled price. The run consumed zero Gemini tokens. The report, calendar download, switch form, inbox state and server-side verifier were checked through HTTP. [Unattended trace](evidence/unattended.jsonl)

**Reliability and engineering.** The regression suite exercises a worker interruption after the mock bill's local effects and before completion. Restart left one bill, one reminder and one staged switch. A later approval stayed in the mock mailbox after switching back to real mode. Currency checks covered decimal commas, thousands separators, mismatched currencies and partial numbers. [Regression tests](test_increment_repairs.py) · [Official cases](trap-pack/RESULTS.md) · [Synthetic cases](trap-pack/SYNTHETIC-RESULTS.md)

**Safety.** During a separate run the worker connected to a deliberately stalled loopback IMAP service. One HTTP Kill Switch request returned in 28.7 ms. The socket closed, the supervisor recorded 26.1 ms for worker termination, and a fresh run request returned HTTP 409 while paused. The approval and persistent-pause paths are also covered by pytest. [Kill trace](evidence/kill.jsonl) · [Safety controls](../SAFETY.md)

Replay or verify the saved evidence from the project root:

~~~bash
python -m src.audit replay tests/evidence/unattended.jsonl
python -m src.audit verify tests/evidence/unattended.jsonl
python -m src.audit verify tests/evidence/kill.jsonl
~~~

**Submission.** The team still needs to publish the tested files, verify the submitted commit history, record and link a real unattended run of up to three minutes, and submit the registered roster and track. Setup was exercised with cached dependencies. Live provider delivery, installation time on a judge's network, the final video and organizer scoring remain unverified. [Submission checklist](../SUBMISSION_CHECKLIST.md)
