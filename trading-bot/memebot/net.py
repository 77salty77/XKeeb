"""HTTP with rate limits and retries. Errors name only the host: URLs can hold API keys."""
from __future__ import annotations

import asyncio
import time
from urllib.parse import urlsplit
from urllib.request import getproxies

import aiohttp


class HttpError(Exception):
    def __init__(self, host: str, status: int, detail: str = ""):
        super().__init__(f"{host}: {f'HTTP {status}' if status else 'connection failed'} {detail}".strip())
        self.status = status
        self.detail = detail


class Limiter:
    def __init__(self, per_second: float):
        self.base = self.gap = 1 / per_second
        self.next = 0.0

    async def wait(self) -> None:
        now = time.monotonic()
        slot = max(now, self.next)
        self.next = slot + self.gap
        if slot > now:
            await asyncio.sleep(slot - now)

    def slow_down(self) -> None:
        """The server said 'too many requests': pause everyone, then go slower."""
        self.gap = min(self.gap * 1.5, max(5.0, self.base))
        self.next = max(self.next, time.monotonic() + 8)

    def speed_up(self) -> None:
        self.gap = max(self.base, self.gap * 0.98)


class Http:
    MAX_BYTES = 8_000_000

    def __init__(self):
        self.session: aiohttp.ClientSession | None = None

    async def __aenter__(self):
        self.session = aiohttp.ClientSession(
            trust_env=True, timeout=aiohttp.ClientTimeout(total=20),
            headers={"User-Agent": "memebot/1.0"})
        return self

    async def __aexit__(self, *exc):
        await self.session.close()

    def websocket(self, url: str):
        # aiohttp only applies HTTPS_PROXY to https:// addresses, not to wss://.
        return self.session.ws_connect(url, heartbeat=20, proxy=getproxies().get("https"))

    async def _once(self, method, url, params, body, headers) -> tuple[int, bytes]:
        async with self.session.request(method, url, params=params, json=body, headers=headers) as r:
            data = await r.content.read(self.MAX_BYTES + 1)
            while len(data) <= self.MAX_BYTES:
                more = await r.content.read(65536)
                if not more:
                    break
                data += more
            if len(data) > self.MAX_BYTES:
                raise HttpError(urlsplit(url).hostname, r.status, "response too large")
            return r.status, data

    async def fetch(self, url, *, method="GET", params=None, body=None, headers=None,
                    limiter: Limiter | None = None, tries: int = 3) -> bytes:
        host = urlsplit(url).hostname or "?"
        attempt = throttled = 0
        while True:
            if limiter:
                await limiter.wait()
            try:
                status, data = await self._once(method, url, params, body, headers)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                err = HttpError(host, 0, type(e).__name__)
            else:
                if status < 400:
                    if limiter:
                        limiter.speed_up()
                    return data
                err = HttpError(host, status, data[:200].decode("utf-8", "replace"))
                if status == 429 and limiter and tries > 1 and throttled < 5:
                    throttled += 1
                    limiter.slow_down()
                    continue
                if status != 429 and status < 500:
                    raise err
            attempt += 1
            if attempt >= tries:
                raise err
            await asyncio.sleep(2 ** (attempt - 1))

    async def json(self, url, **kw):
        import json
        data = await self.fetch(url, **kw)
        try:
            return json.loads(data)
        except ValueError:
            raise HttpError(urlsplit(url).hostname or "?", 200, "did not return JSON") from None
