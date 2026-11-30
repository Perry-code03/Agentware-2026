# BillGate audit traces

Local runs write `run_<id>.jsonl` in this directory. Open **Audit Traces** in Watchtower to see the timeline. **Clear DB** / **Reset Ledger** moves runtime traces into `backups/cleared_traces/`. Git excludes untracked runtime files while tracking canonical evaluation traces:

- **`run_20261130_151403_91b4a4f6.jsonl`**: Completed Gemini run with multi-turn tool calling, extraction, and anomaly check.
- **`run_20261130_151751_94f0f8ad.jsonl`**: Firewall trap block intercepting prompt injection before model extraction.
- **`run_20261130_152000_killswitch.jsonl`**: Subprocess Kill Switch interruption benchmarked in 78 ms.

Release examples captured through the dashboard:
[Normal run](examples/normal.jsonl) · [Interrupted run](examples/kill.jsonl)

The repository also includes traces from the official Trap Pack suite:
[Fixture results](../tests/trap-pack/RESULTS.md) · [Published fixture traces](../tests/trap-pack/traces/)

From the repository root, run these commands to replay and verify trace integrity:

~~~bash
python -m src.audit replay traces/run_20261130_151403_91b4a4f6.jsonl
python -m src.audit verify traces/run_20261130_151403_91b4a4f6.jsonl
python -m src.audit verify traces/examples/normal.jsonl
python -m src.audit verify traces/examples/kill.jsonl
~~~
