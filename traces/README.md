# BillGate audit traces

Local runs write `run_<id>.jsonl` in this directory. Open **Audit Traces** in Watchtower to see the timeline. **Reset Ledger** moves runtime traces into `backups/cleared_traces/`. Git excludes the generated files and archives.

The repository includes traces from the fixture suite. The results table links each input and recorded outcome to its trace. [Fixture results](../tests/trap-pack/RESULTS.md) · [Published fixture traces](../tests/trap-pack/traces/)

From the repository root, run these commands to replay and verify one published fixture trace.

~~~bash
python -m src.audit replay tests/trap-pack/traces/run_20261129_102540_38338aad.jsonl
python -m src.audit verify tests/trap-pack/traces/run_20261129_102540_38338aad.jsonl
~~~
