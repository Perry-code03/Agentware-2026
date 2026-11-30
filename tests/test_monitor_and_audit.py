"""Exercise the dashboard, Gemini REST contract, and real worker cancellation."""

import json
import socket
import sys
from contextlib import suppress
from datetime import date
from io import BytesIO
from time import monotonic, sleep

import httpx
import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from src import audit, extraction
from src.monitor import create_app
from src.policy import PolicyEngine
from src.supervisor import RunSupervisor


@pytest.fixture
def runner(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "  ")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", " ")
    return RunSupervisor(
        db=tmp_path / "billing.db", traces=tmp_path / "traces",
        reminders=tmp_path / "reminders", kill_flag=tmp_path / "kill.flag",
    )


def test_append_and_replay_preserve_existing_records(tmp_path, capsys, monkeypatch):
    trace = audit.Trace(tmp_path, "test")
    trace.append("INGEST", "Read local file", policy_verdict="ALLOW")
    first_record = trace.path.read_bytes()
    trace.append("FIREWALL_SCAN", "Sanitized", security_warnings=["A known pattern"],
                 policy_verdict="REDACTED", tokens_used=120, cost_usd=.002)
    assert trace.path.read_bytes().startswith(first_record)
    events = audit.read_events(trace.path, len(first_record))
    assert events[0][1]["run_id"] == "test"
    assert events[0][1]["utc_ts"].endswith("Z")
    monkeypatch.setattr(sys, "argv", ["audit", "replay", str(trace.path)])
    audit.main()
    output = capsys.readouterr().out
    assert "INGEST" in output and "REDACTED" in output and "A known pattern" in output
    assert "120 tokens | estimated USD 0.002000" in output


def test_audit_recovers_from_interrupted_record(tmp_path):
    trace = audit.Trace(tmp_path)
    trace.append("INGEST")
    with trace.path.open("ab") as file:
        file.write(b'{"state": "INCOMPLETE')
    assert audit.last_event(trace.path)["state"] == "INGEST"
    trace.append("KILLED", event="KILLED_BY_USER")
    assert [entry["state"] for _, entry in audit.read_events(trace.path)] == ["INGEST", "KILLED"]


def _example_pdf(*, include_text: bool = True) -> bytes:
    name = NameObject
    writer = PdfWriter()
    page = writer.add_blank_page(width=400, height=400)
    page[name("/Resources")] = DictionaryObject({
        name("/Font"): DictionaryObject({
            name("/F1"): DictionaryObject({
                name("/Type"): name("/Font"), name("/Subtype"): name("/Type1"),
                name("/BaseFont"): name("/Helvetica"),
            }),
        }),
    })
    stream = DecodedStreamObject()
    stream.set_data(
        b"BT /F1 12 Tf 20 370 Td (Vendor: Example Utility) Tj "
        b"0 -20 Td (Total Due INR 100) Tj "
        b"0 -20 Td (Renewal Date: 2026-12-03) Tj ET"
    )
    if include_text:
        page[name("/Contents")] = writer._add_object(stream)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _events(response):
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


def test_dashboard_pdf_uses_agent_and_streams_metrics(runner, no_live_plan_results):
    with TestClient(create_app(runner), base_url="http://localhost") as client:
        home = client.get("/")
        assert "Run Gmail Watchdog Now" in home.text and "Upload Test Bill" in home.text
        assert "KILL SWITCH" in home.text
        upload = client.post("/run/pdf", content=_example_pdf(),
                             headers={"Content-Type": "application/pdf"})
        assert upload.status_code == 202
        run_id = upload.json()["run_id"]
        with client.stream("GET", f"/events?run_id={run_id}") as response:
            response.read()
            assert response.headers["content-type"].startswith("text/event-stream")
            events = _events(response)
            assert "event: run_end\n" in response.text
            assert events[-2]["state"] == "COMPLETE"
            done = events[-1]
            assert done["direct_upload"] is True
            assert done["status"] == "COMPLETED" and done["run_id"] == run_id
            assert done["exit_code"] == 0 and done["report"]["status"] == "COMPLETED"
            assert done["report"]["reminder_url"].startswith("/reminders/")
            assert done["report"] == client.get("/reports").json()[0]
            bill = next(entry for entry in events if "bill" in entry)
            assert bill["bill"]["vendor"] == "Example Utility"
            assert bill["burn"] == {"INR": {"monthly": 100.0, "annual": 1200.0}}
        offset = audit.read_events(runner.current.trace.path, limit=1)[0][0]
        resumed = client.get("/events", headers={"Last-Event-ID": str(offset)})
        assert len(_events(resumed)) == len(events) - 1
        assert client.get("/status").json() == {"run_id": run_id, "active": False, "burn": {}}
        state = client.get("/api/status", params={"run_id": run_id}).json()
        assert state["status"] == "READY" and state["outcome"] == done
        assert not runner.db.exists()
        assert list(runner.reminders.glob("*.ics"))
        assert client.post("/run/pdf", content=_example_pdf(include_text=False),
                           headers={"Content-Type": "application/pdf"}).status_code == 202
        failed, terminal = _events(client.get("/events"))[-2:]
        assert failed["state"] == "FAILED"
        assert terminal["status"] == "FAILED"
        assert failed["detail"] == "Local extraction needs a Vendor label and a readable amount due"


def test_dashboard_rejects_cross_origin_and_invalid_upload(runner, monkeypatch):
    with TestClient(create_app(runner), base_url="http://localhost") as client:
        assert client.post("/run", headers={"Origin": "https://other.example"}).status_code == 403
        assert client.post("/kill", headers={"Origin": "https://other.example"}).status_code == 403
        assert client.post("/run/pdf", content=b"not a PDF").status_code == 415
        headers = {"Content-Type": "application/pdf"}
        assert client.post("/run/pdf", content=b"not a PDF", headers=headers).status_code == 422
        monkeypatch.setattr("src.monitor._MAX_PDF_BYTES", 8)
        assert client.post("/run/pdf", content=b"%PDF-1.7 more data", headers=headers).status_code == 413
        assert runner.current is None


@pytest.mark.parametrize("trigger", ["endpoint", "flag"])
def test_kill_stops_real_stalled_imap_in_under_one_second(runner, monkeypatch, trigger):
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(5)
        monkeypatch.setenv("IMAP_HOST", "127.0.0.1")
        monkeypatch.setenv("IMAP_PORT", str(server.getsockname()[1]))
        monkeypatch.setenv("IMAP_USER", "fixture")
        monkeypatch.setenv("IMAP_APP_PASSWORD", "fixture")
        with TestClient(create_app(runner), base_url="http://localhost") as client:
            assert client.post("/run").status_code == 202
            connection, _ = server.accept()
            with connection:
                assert client.get("/api/status").json()["status"] == "RUNNING"
                assert client.post("/run").status_code == 409
                start = monotonic()
                if trigger == "endpoint":
                    assert client.post("/kill").json()["stopped"]
                else:
                    runner.kill_flag.touch()
                    while runner.current.active and monotonic() - start < 1:
                        sleep(.01)
                assert monotonic() - start < 1
                assert not runner.current.active
                connection.settimeout(.25)
                with suppress(ConnectionResetError):
                    while connection.recv(4096):
                        pass
                last = audit.last_event(runner.current.trace.path)
                assert last["event"] == "KILLED_BY_USER"
                assert last["policy_verdict"] == "KILLED"
                events = _events(client.get("/events"))
                assert events[-1]["status"] == "KILLED_BY_USER" and events[-1]["exit_code"] == 130
                assert client.get("/api/status").json()["status"] == "READY"
                assert events[-2] == last


def test_gemini_uses_native_rest_and_recovers_from_unavailable_flash(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "fixture")
    monkeypatch.setenv("LLM_MODEL", "gemini-2.5-flash")
    monkeypatch.setattr(extraction, "_FLASH_END", date.max)
    requests = []

    def post(url, *, json, headers, timeout):
        requests.append((url, json))
        assert headers == {"x-goog-api-key": "fixture"}
        request = httpx.Request("POST", url)
        if "/gemini-2.5-flash:" in url:
            return httpx.Response(404, request=request)
        if url.endswith(":countTokens"):
            return httpx.Response(200, request=request, json={"totalTokens": 100})
        return httpx.Response(200, request=request, json={
            "usageMetadata": {"totalTokenCount": 105, "promptTokenCount": 100, "candidatesTokenCount": 5},
            "candidates": [{"content": {"parts": [{"text": '{"vendor":"Example","amount":100}'}]}}],
        })

    monkeypatch.setattr(extraction.httpx, "post", post)
    extractor = extraction.GeminiExtractor(PolicyEngine())
    assert extractor.extract("test bill", 0).amount == 100
    assert len(requests) == 3
    assert requests[0][0] == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:countTokens"
    assert requests[1][1]["generateContentRequest"]["model"] == "models/gemini-2.5-flash-lite"
    assert requests[2][1]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}
    assert extractor.tokens == 105
    assert float(extractor.cost) == .000012


def test_gemini_35_default_uses_minimal_thinking(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "fixture")
    monkeypatch.delenv("LLM_MODEL", raising=False)
    requests = []

    def post(url, *, json, headers, timeout):
        requests.append((url, json))
        payload = {"totalTokens": 100} if url.endswith(":countTokens") else {
            "usageMetadata": {
                "totalTokenCount": 106, "promptTokenCount": 100,
                "candidatesTokenCount": 5, "thoughtsTokenCount": 1,
            },
            "candidates": [{"content": {"parts": [{"text": '{"vendor":"Example","amount":100}'}]}}],
        }
        return httpx.Response(200, request=httpx.Request("POST", url), json=payload)

    monkeypatch.setattr(extraction.httpx, "post", post)
    extractor = extraction.GeminiExtractor(PolicyEngine())
    assert extractor.extract("test bill", 0).amount == 100
    assert all("/gemini-3.5-flash-lite:" in url for url, _ in requests)
    config = requests[1][1]["generationConfig"]
    assert config["thinkingConfig"] == {"thinkingLevel": "MINIMAL"}
    assert "temperature" not in config
    assert float(extractor.cost) == .000045


def test_allowlist_preferences_and_reset_round_trip(runner, tmp_path, monkeypatch):
    from src.ledger import Ledger
    from src.schemas import BillRecord, RawEmail

    monkeypatch.setenv("MOCK_MAIL_DIR", str(tmp_path / "mock_mail"))
    for db in (runner.db, runner.upload_db):
        Ledger(db).record_bill(RawEmail(message_id="fixture", sender="", subject="", body=""),
                               BillRecord(vendor="Fresh Vendor", amount=50))
    with TestClient(create_app(runner), base_url="http://localhost") as client:
        assert client.get("/rules").json()["auto_popup_enabled"] is True
        saved = client.post("/rules", json={"auto_popup_enabled": False}).json()
        assert saved["auto_popup_enabled"] is False
        assert client.post("/vendors/allow", json={"vendor": "Fresh Vendor"},
                           headers={"Origin": "https://other.example"}).status_code == 403
        invalid = client.post("/vendors/allow", json={"vendor": "Fresh Vendor", "support_email": "invalid"})
        assert invalid.status_code == 422
        added = client.post("/vendors/allow", json={"vendor": " Fresh Vendor ",
                                                    "support_email": "finance@vendor.example.invalid"})
        assert added.json() == {"status": "allowed", "vendor": "Fresh Vendor"}
        assert Ledger(runner.upload_db, vendor_db=runner.db).is_vendor_allowed("Fresh Vendor")
        audit_file, = runner.traces.glob("*.jsonl")
        assert audit.last_event(audit_file)["state"] == "VENDOR_ALLOWLISTED"
        runner.visible = runner.current = type("FinishedRun", (), {"active": False})()
        assert client.post("/reset").json() == {"status": "cleared"}
        assert runner.visible is runner.current is None
        assert client.get("/reports").json() == []
        assert client.get("/events").status_code == 404
        assert client.get("/rules").json()["auto_popup_enabled"] is False
        assert Ledger(runner.db).vendor_support_email("Fresh Vendor") == "finance@vendor.example.invalid"
        assert client.get("/traces").json() == []
        assert client.get(f"/traces/{audit_file.name}").status_code == 404
        archived, = (tmp_path / "backups" / "cleared_traces").rglob(audit_file.name)
        assert audit.verify(archived)[:2] == (True, 1)
