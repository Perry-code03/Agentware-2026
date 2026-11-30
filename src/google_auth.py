"""Local desktop OAuth and bounded Google API requests."""

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from src.stop import stopped

SCOPES = tuple("https://www.googleapis.com/auth/" + name
               for name in ("gmail.readonly", "gmail.compose", "calendar"))


class GoogleSyncError(RuntimeError):
    """An operator-safe Google error without provider payloads or credentials."""


def google_paths(root: Path = Path(".")) -> tuple[Path, Path]:
    return (root / (os.getenv("GOOGLE_CREDENTIALS_PATH") or "credentials.json"),
            root / (os.getenv("GOOGLE_TOKEN_PATH") or "token.json"))


def _credentials(path: Path):
    from google.oauth2.credentials import Credentials

    return Credentials.from_authorized_user_file(str(path))


def google_connected() -> bool:
    if os.getenv("GOOGLE_OAUTH_ENABLED", "").strip().lower() != "true":
        return False
    try:
        creds = _credentials(google_paths()[1])
        return creds.has_scopes(SCOPES) and bool(creds.valid or creds.refresh_token)
    except (OSError, ValueError, TypeError, AttributeError, ImportError):
        return False


def check_stop(kill_flag: Path) -> None:
    if stopped(kill_flag):
        raise GoogleSyncError("Google sync skipped because intake is paused")


def authorize_google(*, root: Path = Path("."), kill_flag: Path = Path("kill.flag"),
                     paths: tuple[Path, Path] | None = None) -> None:
    from google_auth_oauthlib.flow import InstalledAppFlow

    class StoppableOAuth(InstalledAppFlow):
        def fetch_token(self, **kwargs):
            check_stop(kill_flag)
            kwargs.setdefault("timeout", 15)
            return super().fetch_token(**kwargs)

    credentials, token = paths if paths is not None else google_paths(root)
    if not credentials.is_file():
        raise GoogleSyncError("Place the Desktop OAuth credentials JSON in the project directory")
    check_stop(kill_flag)
    temporary = None
    try:
        config = json.loads(credentials.read_text(encoding="utf-8"))
        client = config.get("installed", {})
        if (client.get("auth_uri") not in {"https://accounts.google.com/o/oauth2/auth",
                                          "https://accounts.google.com/o/oauth2/v2/auth"}
                or client.get("token_uri") != "https://oauth2.googleapis.com/token"):
            raise GoogleSyncError("Use the Desktop app JSON downloaded from Google Cloud Console")
        flow = StoppableOAuth.from_client_config(config, SCOPES, autogenerate_code_verifier=True)
        # Never print the authorization URL or returned credentials in the wizard.
        creds = flow.run_local_server(host="127.0.0.1", port=0,
                                      authorization_prompt_message=None, timeout_seconds=180)
        if not creds.has_scopes(SCOPES):
            raise GoogleSyncError("Grant Gmail and Calendar permissions to connect Google")
        check_stop(kill_flag)
        token.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=token.parent, prefix=".billgate-token-", delete=False,
                                mode="w", encoding="utf-8") as output:
            temporary = Path(output.name)
            output.write(creds.to_json())
        temporary.replace(token)
    except GoogleSyncError:
        raise
    except Exception as error:
        raise GoogleSyncError(f"Google authorization failed ({type(error).__name__})") from None
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


class GoogleClient:
    def __init__(self, api: str, version: str, kill_flag: Path):
        import httplib2
        from googleapiclient.discovery import build

        self.kill_flag = kill_flag
        self.creds = _credentials(google_paths()[1])
        self.service = build(api, version, http=httplib2.Http(timeout=15), static_discovery=True)

    def execute(self, request):
        from google.auth.transport.requests import Request

        check_stop(self.kill_flag)
        if not self.creds.valid:
            transport = Request()

            def guarded_refresh(*args, **kwargs):
                check_stop(self.kill_flag)
                kwargs["timeout"] = 15
                return transport(*args, **kwargs)

            self.creds.refresh(guarded_refresh)
        check_stop(self.kill_flag)
        self.creds.apply(request.headers)
        return request.execute(num_retries=0)
