"""Run tests and their workers without personal mail, provider credentials or network access."""

import os
import runpy
from pathlib import Path

import pytest
from dotenv import dotenv_values

from src import approval_worker, supervisor, watcher


@pytest.fixture(scope="session", autouse=True)
def offline_python_workers():
    root = Path(__file__).resolve().parents[1]
    offline = root / "tests" / "offline"
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("BILLGUARD_PYTEST_OFFLINE", "1")
        patch.setenv("PYTHON_DOTENV_DISABLED", "1")
        patch.setenv("PYTHONPATH", os.pathsep.join([str(offline), str(root)]))
        runpy.run_path(str(offline / "sitecustomize.py"))
        # Native search clients can use their own networking outside Python's socket module.
        for scheme in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            patch.setenv(scheme, "http://127.0.0.1:1")
        patch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")
        for key in dotenv_values(root / ".env.example", interpolate=False):
            patch.delenv(key, raising=False)
        yield


@pytest.fixture(autouse=True)
def private_test_workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MOCK_MAIL_DIR", str(tmp_path / "mock_mail"))
    monkeypatch.setattr(watcher, "_ENV_FILE", tmp_path / ".env")
    # IMAP settings explicitly read an env file independently of load_dotenv.
    setup = "from pathlib import Path; from src import watcher; watcher._ENV_FILE = Path.cwd() / '.env'; "
    for module in (supervisor, approval_worker):
        monkeypatch.setattr(module, "_BOOTSTRAP", module._BOOTSTRAP.replace("from src.", setup + "from src.", 1))


@pytest.fixture(autouse=True)
def no_live_plan_results(monkeypatch):
    """Keep real worker integration tests independent of live search results."""
    setup = ("import src.pricing as pricing; "
             "pricing._ddgs = lambda *args: []; pricing._keenable = lambda *args: []; ")
    monkeypatch.setattr(supervisor, "_BOOTSTRAP",
                        supervisor._BOOTSTRAP.replace("from src.supervisor", setup + "from src.supervisor"))
