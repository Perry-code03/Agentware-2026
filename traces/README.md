# BillGate audit traces

Local runs write `run_<id>.jsonl` in this directory. Open **Audit Traces** in Watchtower to see the timeline. **Clear DB** moves runtime traces into `backups/cleared_traces/`. Git excludes the generated files and archives.

The repository includes traces from the fixture suite. The results table links each input and recorded outcome to its trace. [Fixture results](../tests/trap-pack/RESULTS.md) · [Published fixture traces](../tests/trap-pack/traces/)

Two release examples were captured through the running dashboard with synthetic data. The first starts with a normal bill in Mock Gmail and finishes with its report and reminder. The second stops an upload during local OCR. The elapsed stop time is recorded in the final event. [Normal run](examples/normal.jsonl) · [Interrupted run](examples/kill.jsonl)

From the repository root, replay the normal run and verify both hash chains.

~~~bash
python -m src.audit replay traces/examples/normal.jsonl
python -m src.audit verify traces/examples/normal.jsonl
python -m src.audit verify traces/examples/kill.jsonl
~~~
