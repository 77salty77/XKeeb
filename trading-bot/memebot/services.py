"""Clients for the outside services: Solana RPC, Jupiter, DexScreener, RugCheck."""
from __future__ import annotations

import time

from .models import Quote, Snapshot
from .net import Http, HttpError, Limiter

WSOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
STABLES = {USDC, USDT}
MONEY = STABLES | {WSOL}
TOKEN_PROGRAMS = ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")


class NoRoute(Exception):
    """The service answered, and there is no way to make this trade."""


def num(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class Rpc:
    def __init__(self, http: Http, url: str):
        self.http, self.url = http, url
        self.limiter = Limiter(2 if "api.mainnet-beta.solana.com" in url else 10)

    async def call(self, method: str, params: list):
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        out = await self.http.json(self.url, method="POST", body=body, limiter=self.limiter)
        if out.get("error"):
            raise HttpError("solana-rpc", 200, f"{method}: {out['error'].get('message', 'error')}")
        return out.get("result")

    async def balance(self, owner: str) -> int:
        return (await self.call("getBalance", [owner, {"commitment": "confirmed"}]))["value"]

    async def token_balance(self, owner: str, mint: str) -> int:
        res = await self.call("getTokenAccountsByOwner", [
            owner, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        return sum(int(a["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"])
                   for a in res["value"])

    async def holdings(self, owner: str) -> dict[str, float]:
        """Every token an address holds, in whole tokens. Public data, needs no key."""
        out: dict[str, float] = {}
        for program in TOKEN_PROGRAMS:
            res = await self.call("getTokenAccountsByOwner", [
                owner, {"programId": program}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
            for a in res["value"]:
                info = a["account"]["data"]["parsed"]["info"]
                amount = num(info["tokenAmount"].get("uiAmountString"))
                if amount:
                    out[info["mint"]] = out.get(info["mint"], 0) + amount
        return out

    async def mint_info(self, mint: str) -> dict | None:
        """Parsed mint data, or None when the address is not a token mint."""
        res = await self.call("getAccountInfo", [
            mint, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        data = ((res or {}).get("value") or {}).get("data")
        parsed = data.get("parsed") if isinstance(data, dict) else None
        if not parsed or parsed.get("type") != "mint":
            return None
        return parsed["info"]

    async def signatures(self, address: str, limit: int, until=None, before=None) -> list[dict]:
        opts = {"limit": limit, "commitment": "confirmed"}
        if until:
            opts["until"] = until
        if before:
            opts["before"] = before
        return await self.call("getSignaturesForAddress", [address, opts]) or []

    async def transaction(self, signature: str) -> dict | None:
        """None when it cannot be read, so one odd transaction never blocks the rest."""
        try:
            return await self.call("getTransaction", [signature, {
                "encoding": "jsonParsed", "commitment": "confirmed",
                "maxSupportedTransactionVersion": 1}])
        except HttpError as e:
            if e.status == 200:  # the RPC answered, but with an error about this transaction
                return None
            raise


class Jupiter:
    BASE = "https://api.jup.ag/swap/v2"

    def __init__(self, http: Http, key: str = ""):
        self.http = http
        self.headers = {"x-api-key": key} if key else {}
        self.limiter = Limiter(1.0 if key else 0.5)
        self._sol_usd = (0.0, 0.0)

    async def order(self, src: str, dst: str, amount: int, taker: str | None = None,
                    slippage_bps: int | None = None) -> Quote:
        params = {"inputMint": src, "outputMint": dst, "amount": str(int(amount))}
        if taker:
            params["taker"] = taker
        if slippage_bps:
            params["slippageBps"] = str(slippage_bps)
        try:
            data = await self.http.json(f"{self.BASE}/order", params=params, headers=self.headers,
                                        limiter=self.limiter)
        except HttpError as e:
            if e.status in (400, 404, 422):
                raise NoRoute(e.detail) from None
            raise
        out = int(num(data.get("outAmount")))
        if out <= 0:
            raise NoRoute(str(data.get("errorMessage") or data.get("errorCode") or "no route"))
        return Quote(int(amount), out, data)

    async def execute(self, signed_tx: str, order: dict) -> dict:
        body = {"signedTransaction": signed_tx, "requestId": order["requestId"]}
        if order.get("lastValidBlockHeight") is not None:
            body["lastValidBlockHeight"] = order["lastValidBlockHeight"]
        # One try only: the caller checks the chain before anything is sent again.
        return await self.http.json(f"{self.BASE}/execute", method="POST", body=body,
                                    headers=self.headers, tries=1)

    async def sol_usd(self, max_age: float = 60) -> float:
        ts, price = self._sol_usd
        if time.time() - ts > max_age:
            price = (await self.order(WSOL, USDC, 10 ** 9)).amount_out / 1e6
            self._sol_usd = (time.time(), price)
        return price


class DexScreener:
    BASE = "https://api.dexscreener.com"

    def __init__(self, http: Http):
        self.http = http
        self.pairs_limit, self.list_limit = Limiter(4), Limiter(0.8)

    async def snapshots(self, mints: list[str]) -> dict[str, Snapshot]:
        found: dict[str, Snapshot] = {}
        for i in range(0, len(mints), 30):
            pairs = await self.http.json(f"{self.BASE}/tokens/v1/solana/{','.join(mints[i:i + 30])}",
                                         limiter=self.pairs_limit)
            for pair in pairs or []:
                snap = self.parse(pair)
                old = found.get(snap.mint)
                if not old or (snap.liquidity_usd or 0) > (old.liquidity_usd or 0):
                    found[snap.mint] = snap
        return found

    @staticmethod
    def parse(p: dict) -> Snapshot:
        base = p.get("baseToken") or {}
        liq = (p.get("liquidity") or {}).get("usd")
        m5 = (p.get("txns") or {}).get("m5") or {}
        change = p.get("priceChange") or {}
        created = num(p.get("pairCreatedAt")) / 1000
        return Snapshot(
            mint=base.get("address", ""), symbol=str(base.get("symbol", "?"))[:20],
            dex=p.get("dexId", ""), pair=p.get("pairAddress", ""),
            liquidity_usd=None if liq is None else num(liq),
            price_usd=num(p.get("priceUsd")), market_cap_usd=num(p.get("marketCap") or p.get("fdv")),
            volume_m5=num((p.get("volume") or {}).get("m5")),
            buys_m5=int(num(m5.get("buys"))), sells_m5=int(num(m5.get("sells"))),
            change_m5=num(change.get("m5")), change_h1=num(change.get("h1")),
            age_min=(time.time() - created) / 60 if created else 0,
            name=str(base.get("name", ""))[:60], created=created,
            volume_h24=num((p.get("volume") or {}).get("h24")),
            change_h24=None if change.get("h24") is None else num(change["h24"]))

    async def pools(self, mint: str) -> list[Snapshot]:
        """Everywhere a coin trades, busiest first."""
        r = await self.http.json(f"{self.BASE}/token-pairs/v1/solana/{mint}", limiter=self.pairs_limit)
        found = [self.parse(p) for p in r or []]
        return sorted((s for s in found if s.mint == mint), key=lambda s: -s.volume_h24)

    async def search(self, text: str) -> list[Snapshot]:
        r = await self.http.json(f"{self.BASE}/latest/dex/search", params={"q": text}, limiter=self.pairs_limit)
        return [self.parse(p) for p in r.get("pairs") or [] if p.get("chainId") == "solana"]

    async def trending(self) -> list[str]:
        mints: dict[str, None] = {}
        for path in ("token-boosts/top/v1", "token-boosts/latest/v1", "token-profiles/latest/v1"):
            for row in await self.http.json(f"{self.BASE}/{path}", limiter=self.list_limit) or []:
                if row.get("chainId") == "solana" and row.get("tokenAddress"):
                    mints[row["tokenAddress"]] = None
        return list(mints)


class RugCheck:
    BASE = "https://api.rugcheck.xyz/v1"

    def __init__(self, http: Http):
        self.http, self.limiter = http, Limiter(1)

    async def report(self, mint: str) -> dict:
        return await self.http.json(f"{self.BASE}/tokens/{mint}/report", limiter=self.limiter)
