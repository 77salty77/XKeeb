"""Where trade ideas come from. Every feed only *suggests*; the engine decides."""
from __future__ import annotations

import asyncio
import datetime
import email.utils
import json
import logging
import re
import time
from xml.etree import ElementTree

from solders.pubkey import Pubkey

from .chain import grade, history, parse_swap
from .config import LAMPORTS, Config, Leader
from .models import ExitSignal, Signal, Snapshot
from .net import Http, HttpError, Limiter
from .services import MONEY, DexScreener, Jupiter, NoRoute, Rpc, num
from .store import Store, day_start

log = logging.getLogger("memebot.feeds")
ADDRESS = re.compile(r"(?<![1-9A-HJ-NP-Za-km-z])[1-9A-HJ-NP-Za-km-z]{32,44}(?![1-9A-HJ-NP-Za-km-z])")
GOOD = set("launch launches launched listing listed lists partnership partners surges soars rallies "
           "rebounds jumps approval approved adopts integrates bullish record buys burn upgrade".split())
BAD = set("hack hacked exploit exploited rug rugged scam fraud lawsuit sues sued arrested charged "
          "delist delisted delisting crash crashes plunges dumps drained breach investigation "
          "seizes seized ponzi halted bankrupt insolvent phishing warning avoid".split())


def tone(text: str) -> int:
    """-1 bad, 0 neutral, 1 good. Any bad word wins."""
    words = set(re.findall(r"[a-z]+", text.lower()))
    return -1 if words & BAD else 1 if words & GOOD else 0


def addresses(text: str) -> list[str]:
    out = []
    for a in ADDRESS.findall(text):
        try:
            Pubkey.from_string(a)
        except ValueError:
            continue
        if a not in MONEY and a not in out:
            out.append(a)
    return out


class CopyFeed:
    """Follows wallets on-chain, so it sees trades made from any app, fomo included."""

    def __init__(self, cfg: Config, store: Store, rpc: Rpc, jup: Jupiter, emit):
        self.cfg, self.store, self.rpc, self.jup, self.emit = cfg.copy, store, rpc, jup, emit
        self.cursor: dict[str, str] = {}
        # Buys are copied only from approved leaders; sells are always acted on.
        self.approved = set() if self.cfg.require_vet else {x.address for x in self.cfg.leaders}

    def leaders(self) -> dict[str, Leader]:
        """From config.toml plus anyone added with 'follow' while running."""
        out = {x.address: x for x in self.cfg.leaders}
        for address, name in self.store.get("leaders", {}).items():
            out.setdefault(address, Leader(name, address))
        return out

    async def run(self) -> None:
        if not self.leaders():
            log.warning("copy: nobody to follow yet")
        running: dict[str, list[asyncio.Task]] = {}
        try:
            while True:
                want = self.leaders()
                for address, leader in want.items():
                    if address not in running:
                        running[address] = [asyncio.create_task(self.follow(leader))]
                        if self.cfg.require_vet:
                            running[address].append(asyncio.create_task(self.vet_loop(leader)))
                        else:
                            self.approved.add(address)
                for address in running.keys() - want.keys():
                    for t in running.pop(address):
                        t.cancel()
                    self.approved.discard(address)
                for t in [t for ts in running.values() for t in ts if t.done()]:
                    t.result()  # a crash surfaces here, and the feed is restarted
                await asyncio.sleep(3)
        finally:
            for t in [t for ts in running.values() for t in ts]:
                t.cancel()

    async def vet_loop(self, leader: Leader) -> None:
        """Runs beside `follow`, so a leader's sells are never missed while this works."""
        while True:
            saved = self.store.get(f"vet:{leader.address}")
            try:
                if not saved or time.time() - saved["ts"] > 86400:
                    log.info("copy: checking %s's record, this takes a few minutes", leader.name)
                    swaps = await history(self.rpc, leader.address, self.cfg.vet_transactions,
                                          await self.jup.sol_usd())
                    saved = {"ts": time.time(), **grade(swaps, time.time()).dict()}
                    self.store.set(f"vet:{leader.address}", saved)
            except (HttpError, NoRoute) as e:
                log.warning("copy: could not check %s: %s", leader.name, e)
                await asyncio.sleep(60)
                continue
            if saved["ok"]:
                self.approved.add(leader.address)
                log.info("copy: following %s", leader.name)
            else:
                self.approved.discard(leader.address)
                log.warning("copy: NOT following %s: %s", leader.name, "; ".join(saved["reasons"]))
            await asyncio.sleep(max(60, saved["ts"] + 86401 - time.time()))

    async def follow(self, leader: Leader) -> None:
        while True:
            try:
                await self.poll(leader)
            except (HttpError, NoRoute) as e:
                log.warning("copy %s: %s", leader.name, e)
                await asyncio.sleep(10)
            await asyncio.sleep(self.cfg.poll_s)

    async def poll(self, leader: Leader) -> None:
        addr = leader.address
        if addr not in self.cursor:  # start from now; old trades are not ours to copy
            newest = await self.rpc.signatures(addr, 1)
            self.cursor[addr] = newest[0]["signature"] if newest else ""
            return
        sigs = await self.rpc.signatures(addr, 25, until=self.cursor[addr] or None)
        price = await self.jup.sol_usd() if sigs else 0
        for s in reversed(sigs):
            if not s.get("err"):
                tx = await self.rpc.transaction(s["signature"])
                if tx is None and time.time() - (s.get("blockTime") or 0) < self.cfg.max_delay_s:
                    return  # listed but not readable yet; try again next round
                self.handle(leader, parse_swap(tx, addr, price))
            self.cursor[addr] = s["signature"]

    def handle(self, leader: Leader, swap) -> None:
        if not swap:
            return
        source = f"wallet:{leader.address}"
        if swap.side == "sell":
            if swap.fraction >= 0.2:
                self.emit(ExitSignal(swap.mint, 1.0 if swap.fraction >= 0.9 else swap.fraction,
                                     "leader-sold", source))
        elif leader.address in self.approved and swap.lamports >= self.cfg.min_leader_sol * LAMPORTS:
            self.emit(Signal("copy", swap.mint, source, ts=swap.ts,
                             leader_price=swap.lamports / swap.qty, note=leader.name))


def snipe_ok(s: Snapshot, c) -> bool:
    return (s.buys_m5 >= c.min_buys_m5 and s.buy_ratio >= c.min_buy_ratio
            and c.min_market_cap_usd <= s.market_cap_usd <= c.max_market_cap_usd)


def scalp_ok(s: Snapshot, c) -> bool:
    return ((s.liquidity_usd or 0) >= c.min_liquidity_usd and s.volume_m5 >= c.min_volume_m5_usd
            and s.buys_m5 + s.sells_m5 >= c.min_txns_m5 and s.buy_ratio >= c.min_buy_ratio
            and c.min_change_m5_pct <= s.change_m5 <= c.max_change_m5_pct
            and s.change_h1 > -10 and s.age_min >= c.min_age_min)


class SnipeFeed:
    URL = "wss://pumpportal.fun/api/data"

    def __init__(self, cfg: Config, http: Http, dex: DexScreener, emit):
        self.cfg, self.http, self.dex, self.emit = cfg.snipe, http, dex, emit
        self.waiting: dict[str, float] = {}

    def on_launch(self, msg: dict) -> None:
        mint = msg.get("mint")
        if not mint or msg.get("txType") != "create":
            return
        if msg.get("is_mayhem_mode"):
            return  # pump.fun's own agent trades these at random, so buying is not real demand
        if num(msg.get("solAmount")) > self.cfg.max_creator_buy_sol:
            return  # creator loaded up on their own coin
        if len(self.waiting) < 500:
            self.waiting[mint] = time.time() + self.cfg.delay_s

    async def judge(self) -> None:
        while True:
            await asyncio.sleep(5)
            now = time.time()
            due = [m for m, t in self.waiting.items() if t <= now]
            for m in due:
                del self.waiting[m]
            if due:
                try:
                    snaps = await self.dex.snapshots(due)
                except HttpError as e:
                    log.warning("snipe: %s", e)
                    continue
                for s in snaps.values():
                    if snipe_ok(s, self.cfg):
                        self.emit(Signal("snipe", s.mint, "pumpfun", note=s.symbol))

    async def listen(self) -> None:
        async with self.http.websocket(self.URL) as ws:
            await ws.send_json({"method": "subscribeNewToken"})
            log.info("snipe: watching new launches")
            async for m in ws:
                if m.type.name == "TEXT":
                    try:
                        data = json.loads(m.data)
                    except ValueError:
                        continue
                    if isinstance(data, dict):
                        self.on_launch(data)
        raise ConnectionError("launch stream closed")

    async def run(self) -> None:
        async with asyncio.TaskGroup() as tg:
            tg.create_task(self.listen())
            tg.create_task(self.judge())


class ScalpFeed:
    def __init__(self, cfg: Config, dex: DexScreener, emit):
        self.cfg, self.dex, self.emit = cfg.scalp, dex, emit
        self.always = list(dict.fromkeys([*cfg.scalp.watch, *cfg.news.keywords.values()]))

    async def run(self) -> None:
        universe, refreshed = [], 0.0
        while True:
            if time.time() - refreshed > 120:
                universe = list(dict.fromkeys([*self.always, *await self.dex.trending()]))[:120]
                refreshed = time.time()
            for s in (await self.dex.snapshots(universe)).values():
                if scalp_ok(s, self.cfg):
                    self.emit(Signal("scalp", s.mint, "momentum", note=s.symbol))
            await asyncio.sleep(self.cfg.poll_s)


class SocialFeed:
    URL = "https://api.x.com/2/tweets/search/recent"

    def __init__(self, cfg: Config, store: Store, http: Http, bearer: str, emit):
        self.cfg, self.store, self.http, self.bearer, self.emit = cfg.social, store, http, bearer, emit
        self.limiter = Limiter(0.4)

    def budget(self) -> int:
        used = self.store.get("x_used", {"day": 0, "n": 0})
        return self.cfg.max_posts_per_day - (used["n"] if used["day"] == day_start() else 0)

    def spend(self, n: int) -> None:
        self.store.set("x_used", {"day": day_start(), "n": self.cfg.max_posts_per_day - self.budget() + n})

    async def poll(self, group: list[str]) -> None:
        left = self.budget()
        if left < 10:  # the API's smallest page is 10 posts
            return
        key = "x_since:" + ",".join(group)
        since = self.store.get(key)
        params = {"query": f"({' OR '.join('from:' + a for a in group)}) -is:retweet",
                  "max_results": str(min(50, left) if since else 10),
                  "tweet.fields": "created_at,author_id"}
        if since:
            params["since_id"] = since
        try:
            data = await self.http.json(self.URL, params=params, limiter=self.limiter,
                                        headers={"Authorization": f"Bearer {self.bearer}"})
        except HttpError as e:
            if since and e.status == 400:  # cursor older than the 7 days X searches
                self.store.set(key, None)
            raise
        posts = data.get("data") or []
        self.spend(len(posts))
        if posts:
            self.store.set(key, str(max(int(p["id"]) for p in posts)))
        if since:  # the first page only sets the cursor
            for p in posts:
                self.handle(p)

    def handle(self, post: dict) -> None:
        # Only contract addresses count. Tickers are trivially faked.
        mints = addresses(post.get("text", ""))
        if not mints or len(mints) > 3:
            return
        for mint in mints:
            if tone(post["text"]) < 0:
                self.emit(ExitSignal(mint, 1.0, "bad-post"))
            else:
                self.emit(Signal("social", mint, f"x:{post.get('author_id', '?')}",
                                 note=f"post {post.get('id')}"))

    async def run(self) -> None:
        if not self.bearer or not self.cfg.accounts:
            log.warning("social: needs X_BEARER_TOKEN and social.accounts, staying off")
            return
        names = [a.lstrip("@") for a in self.cfg.accounts if re.fullmatch(r"@?\w{1,15}", a)]
        groups = [names[i:i + 15] for i in range(0, len(names), 15)]
        while True:
            for g in groups:
                await self.poll(g)
            await asyncio.sleep(self.cfg.poll_s)


def parse_feed(data: bytes) -> list[tuple[str, str, float]]:
    """(id, title, unix time) for RSS or Atom."""
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise ValueError("feed uses XML features that are not needed or trusted")
    out = []
    for el in ElementTree.fromstring(data).iter():
        if el.tag.rsplit("}", 1)[-1] not in ("item", "entry"):
            continue
        f = {c.tag.rsplit("}", 1)[-1]: (c.text or "").strip() for c in el}
        when = f.get("pubDate") or f.get("published") or f.get("updated") or ""
        try:
            ts = email.utils.parsedate_to_datetime(when).timestamp()
        except (ValueError, TypeError):
            try:
                ts = datetime.datetime.fromisoformat(when).timestamp()
            except ValueError:
                ts = 0.0
        out.append((f.get("guid") or f.get("id") or f.get("link") or f.get("title", ""),
                    f.get("title", ""), ts))
    return out


class NewsFeed:
    def __init__(self, cfg: Config, http: Http, emit):
        self.cfg, self.http, self.emit = cfg.news, http, emit
        self.seen: dict[str, None] = {}
        self.words = [(re.compile(rf"(?<!\w){re.escape(k)}(?!\w)", re.I), k, m)
                      for k, m in self.cfg.keywords.items()]

    def handle(self, uid: str, title: str, ts: float) -> None:
        if uid in self.seen:
            return
        self.seen[uid] = None
        while len(self.seen) > 5000:
            self.seen.pop(next(iter(self.seen)))
        if time.time() - ts > self.cfg.max_age_min * 60:
            return
        t = tone(title)
        for rx, word, mint in self.words:
            if t and rx.search(title):
                log.info("news: %r", title[:120])
                self.emit(ExitSignal(mint, 1.0, "bad-news") if t < 0 else
                          Signal("news", mint, f"news:{word}", note=title[:120]))

    async def run(self) -> None:
        if not self.words or not self.cfg.feeds:
            log.warning("news: add [news.keywords] in config.toml to use it, staying off")
            return
        while True:
            for url in self.cfg.feeds:
                try:
                    for item in parse_feed(await self.http.fetch(url)):
                        self.handle(*item)
                except (HttpError, ValueError, ElementTree.ParseError) as e:
                    log.warning("news: %s", e)
            await asyncio.sleep(self.cfg.poll_s)
