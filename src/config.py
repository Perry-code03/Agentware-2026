"""Read secrets only from the BillGuard project directory."""
from pathlib import Path

from dotenv import load_dotenv as _load_dotenv

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


def load_dotenv() -> bool:
    return _load_dotenv(ENV_FILE)
