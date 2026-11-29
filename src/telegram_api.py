"""Bounded Telegram Bot API requests with policy checks before network access."""

import re
from pathlib import Path

import httpx

from src.policy import PolicyEngine
from src.upload import MAX_BILL_BYTES as MAX_PDF_BYTES, check_upload

_BASE = "https://api.telegram.org"
_ACTIONS = {
    "getUpdates": "telegram_poll", "getFile": "telegram_download",
    "sendMessage": "telegram_reply", "sendDocument": "telegram_reply",
    "answerCallbackQuery": "telegram_reply",
}


class TelegramError(RuntimeError):
    pass


class TelegramAPI:
    def __init__(self, token: str, client: httpx.AsyncClient) -> None:
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise TelegramError("Invalid Telegram bot token format")
        self._token = token
        self._client = client
        self._policy = PolicyEngine()

    async def call(self, method: str, *, data: dict, files: dict | None = None):
        self._policy.check_action(_ACTIONS[method])
        try:
            url = f"{_BASE}/bot{self._token}/{method}"
            if files:
                response = await self._client.post(url, data=data, files=files)
            else:
                response = await self._client.post(url, json=data)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or not payload.get("ok") or "result" not in payload:
                raise TelegramError(f"Telegram rejected {method}")
            return payload["result"]
        except httpx.HTTPStatusError as error:
            raise TelegramError(f"Telegram {method} returned HTTP {error.response.status_code}") from None
        except (httpx.RequestError, ValueError):
            raise TelegramError(f"Telegram {method} failed") from None

    async def download_pdf(self, file_id: str, target: Path) -> None:
        await self.download_bill(file_id, target)

    async def download_bill(self, file_id: str, target: Path) -> None:
        info = await self.call("getFile", data={"file_id": file_id})
        path = info.get("file_path", "") if isinstance(info, dict) else ""
        if not isinstance(path, str) or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*", path, re.ASCII):
            raise TelegramError("Telegram did not return a usable download path")
        if any(part in {".", ".."} for part in path.split("/")):
            raise TelegramError("Telegram returned an invalid download path")
        self._policy.check_action("telegram_download")
        url = f"{_BASE}/file/bot{self._token}/{path}"
        try:
            async with self._client.stream("GET", url) as response:
                response.raise_for_status()
                size = 0
                with target.open("wb") as file:
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_PDF_BYTES:
                            raise TelegramError("Telegram files are limited to 15 MiB")
                        file.write(chunk)
        except httpx.HTTPError:
            raise TelegramError("Telegram bill download failed") from None
        try:
            check_upload(target)
        except ValueError as error:
            raise TelegramError(str(error)) from None


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(35, connect=10))
