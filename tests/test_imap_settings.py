import imaplib
from unittest.mock import MagicMock

import pytest
from dotenv import load_dotenv

from src import watcher
from src.daemon import BillDaemon, imap_configured


def test_dashboard_imap_reads_changes_to_dotenv(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("IMAP_HOST=imap.example.org\nIMAP_USER=your_inbox\nIMAP_APP_PASSWORD=xxxx\n")
    monkeypatch.setattr(watcher, "_ENV_FILE", path)
    for name in watcher.IMAP_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    watcher.load_monitor_env(lambda: load_dotenv(path))
    assert not imap_configured()
    path.write_text("IMAP_HOST=imap.example.org\nIMAP_USER=fixture@example.org\nIMAP_APP_PASSWORD=newpass\n")
    assert imap_configured()
    assert watcher.imap_settings()["IMAP_APP_PASSWORD"] == "newpass"
    monkeypatch.setenv("IMAP_USER", "override@example.org")
    assert watcher.imap_settings()["IMAP_USER"] == "override@example.org"


def test_login_failure_reports_gmail_reason_without_credentials(monkeypatch):
    for name, value in {
        "IMAP_HOST": "imap.example.org", "IMAP_PORT": "993",
        "IMAP_USER": "fixture@example.org", "IMAP_APP_PASSWORD": "fixture-token",
    }.items():
        monkeypatch.setenv(name, value)
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.login.side_effect = imaplib.IMAP4.error(
        b"[AUTHENTICATIONFAILED] Invalid credentials (Failure): fixture-token"
    )
    monkeypatch.setattr(watcher.imaplib, "IMAP4_SSL", lambda *args, **kwargs: connection)
    with pytest.raises(watcher.IMAPFailure) as caught:
        watcher.fetch_unread_bills_imap()
    assert "[AUTHENTICATIONFAILED] Invalid credentials (Failure)" in str(caught.value)
    assert "fixture-token" not in str(caught.value)
    connection.select.assert_not_called()


def test_daemon_defaults_to_twenty_seconds(tmp_path):
    assert BillDaemon(None, tmp_path).interval == 20
