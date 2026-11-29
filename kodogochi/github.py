"""GitHub REST: один клиент, токен передаётся в каждый вызов (JWT приложения или токен установки)."""
from __future__ import annotations

import time

import httpx

API = "https://api.github.com"
PER_PAGE = 100
MAX_PAGES = 5
MAX_DOWNLOAD = 8 * 1024 * 1024
DOWNLOAD_TIMEOUT = 30


class GitHubError(Exception):
    def __init__(self, status: int, message: str = ""):
        super().__init__(f"GitHub {status} {message}")
        self.status = status


class RateLimited(GitHubError):
    def __init__(self, retry_after: float):
        super().__init__(429, f"retry after {retry_after:.0f}s")
        self.retry_after = retry_after


class GitHub:
    def __init__(self, base_url: str = API, transport: httpx.AsyncBaseTransport | None = None):
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "kodogochi"}
        self.http = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=10, transport=transport)
        self.rate_remaining: int | None = None

    async def close(self) -> None:
        await self.http.aclose()

    def _check(self, resp: httpx.Response) -> None:
        remaining = resp.headers.get("x-ratelimit-remaining")
        if remaining is not None and remaining.isdigit():
            self.rate_remaining = int(remaining)
        if resp.status_code == 429 or (resp.status_code == 403 and remaining == "0"):
            retry = resp.headers.get("retry-after")
            if retry is None and resp.headers.get("x-ratelimit-reset"):
                retry = float(resp.headers["x-ratelimit-reset"]) - time.time()
            raise RateLimited(max(1.0, float(retry or 60)))
        if resp.status_code >= 400:
            message = ""
            if resp.content:
                try:
                    message = str(resp.json().get("message", ""))
                except ValueError:
                    message = resp.text[:200]
            raise GitHubError(resp.status_code, message)

    async def request(self, method: str, path: str, token: str | None = None, params: dict | None = None,
                      json: dict | None = None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        resp = await self.http.request(method, path, params=params, json=json, headers=headers)
        self._check(resp)
        return resp.json() if resp.content else None

    async def download(self, path: str, token: str, max_bytes: int = MAX_DOWNLOAD) -> str:
        """Текст по ссылке с редиректом (логи job). Ссылка живёт минуту, поэтому читаем сразу; при переходе
        на другой хост httpx сам убирает Authorization. Если файл больше лимита, остаётся его конец."""
        async with self.http.stream("GET", path, headers={"Authorization": f"Bearer {token}"},
                                    follow_redirects=True, timeout=DOWNLOAD_TIMEOUT) as resp:
            if resp.status_code >= 400:
                await resp.aread()
            self._check(resp)
            buf = bytearray()
            async for chunk in resp.aiter_bytes():
                buf += chunk
                if len(buf) > max_bytes:
                    del buf[:len(buf) - max_bytes]
        return buf.decode("utf-8", errors="replace")

    async def get(self, path: str, token: str | None = None, params: dict | None = None):
        return await self.request("GET", path, token, params)

    async def post(self, path: str, token: str | None = None, json: dict | None = None):
        return await self.request("POST", path, token, json=json)

    async def pages(self, path: str, token: str, key: str | None = None, params: dict | None = None) -> list:
        """Постраничный список: key — поле с массивом в ответе (если ответ не список)."""
        items: list = []
        for page in range(1, MAX_PAGES + 1):
            data = await self.get(path, token, {**(params or {}), "per_page": PER_PAGE, "page": page})
            chunk = data[key] if key else data
            items += chunk
            if len(chunk) < PER_PAGE:
                break
        return items
