"""News radar: turns stories into coin names, finds those coins, scores them and keeps score of itself.

It only researches, it never buys. A number it cannot find is shown as "not found", never guessed.
"""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import re
import time
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .config import Radar as RadarCfg, SafetyCfg
from .models import Snapshot
from .net import Http, HttpError, Limiter
from .safety import top10_pct
from .services import DexScreener, RugCheck, num
from .store import Store

log = logging.getLogger("memebot.radar")
STAGES = ("breaking", "building", "coming")
FACTORS = ("event", "match", "early", "safety")
# Any one of these can cost you everything; the others only make it worse.
SERIOUS = {"mint", "freeze", "unlocked", "whales", "linked", "thin", "empty", "rugged", "unchecked", "ran"}
WEEK = 7 * 86400
SCHEMA = """
CREATE TABLE IF NOT EXISTS picks(
  id INTEGER PRIMARY KEY, mint TEXT, pair TEXT, symbol TEXT, story TEXT, ts REAL, price REAL,
  last REAL, best REAL, checked REAL, state TEXT DEFAULT 'open', shown INTEGER, average REAL,
  scores TEXT, flags TEXT);
"""


@dataclass
class Story:
    title: str
    names: list[str]
    stage: str = "building"
    event: float = 5        # how big it is, 1-10: a judgement, made by whoever wrote it down
    when: str = ""          # date of a coming event, YYYY-MM-DD
    ends: str = ""          # when the hype likely ends
    why: str = ""
    wrong: str = ""         # what would prove it wrong
    source: str = ""


@dataclass
class Coin:
    mint: str
    symbol: str
    name: str
    story: str
    price: float
    pair: str = ""
    created: float = 0
    market_cap: float = 0
    liquidity: float | None = None
    volume24: float = 0
    change24: float | None = None
    change7: float | None = None
    top10: float | None = None
    twins: int = 0
    flags: dict[str, str] = field(default_factory=dict)
    scores: dict[str, float] = field(default_factory=dict)
    average: float = 0

    @property
    def good(self) -> bool:
        return self.average >= 7 and not SERIOUS & self.flags.keys()


def norm(text: str) -> str:
    return re.sub(r"[\W_]", "", text.lower())


def load_stories(path: str | Path) -> list[Story]:
    p = Path(path)
    if not p.exists():
        return []
    out = []
    for row in tomllib.loads(p.read_text("utf-8")).get("story", []):
        s = Story(**{**row, "when": str(row.get("when", ""))})
        if s.stage not in STAGES or not s.names or not 1 <= s.event <= 10:
            raise ValueError(f"story {s.title!r} needs a stage ({', '.join(STAGES)}), names and event 1-10")
        out.append(s)
    return out


def matches(name: str, snap: Snapshot) -> float:
    """10 when the coin is called exactly that, less when the name is only part of it."""
    want, symbol, full = norm(name), norm(snap.symbol), norm(snap.name)
    if not want:
        return 0
    if want == full:
        return 10
    if want == symbol:
        return 9 if len(want) > 4 else 7  # short tickers mean many things
    return 6 if len(want) >= 5 and want in full else 0


def linked_wallets(report: dict) -> int:
    """Wallets RugCheck ties together, or a group holding almost exactly the same amount."""
    known = report.get("knownAccounts") or {}
    amounts = sorted(num(h.get("pct")) for h in report.get("topHolders") or []
                     if h.get("owner") not in known and num(h.get("pct")) >= 0.3)
    same = max((sum(1 for b in amounts if a <= b <= a * 1.02) for a in amounts), default=0)
    return max(int(num(report.get("graphInsidersDetected"))), same if same >= 6 else 0)


def lock_pct(report: dict) -> float | None:
    """How much of the biggest pool's liquidity cannot be pulled out."""
    pools = [m["lp"] for m in report.get("markets") or [] if isinstance(m.get("lp"), dict)]
    if not pools:
        return None
    worth = lambda lp: num(lp.get("baseUSD")) + num(lp.get("quoteUSD")) or num(lp.get("lpLockedUSD"))
    return num(max(pools, key=worth).get("lpLockedPct"))


def find_flags(c: Coin, report: dict | None, cfg: SafetyCfg) -> dict[str, str]:
    f = {}
    if report is None:
        f["unchecked"] = "RugCheck has no report, so its safety is unknown"
    else:
        if report.get("mintAuthority"):
            f["mint"] = "more coins can be minted"
        if report.get("freezeAuthority"):
            f["freeze"] = "the creator can freeze your coins"
        if report.get("rugged") or num(report.get("score_normalised")) > cfg.max_rugcheck_score:
            f["rugged"] = f"RugCheck risk score {num(report.get('score_normalised')):.0f} of 100"
        lock = lock_pct(report)
        if lock is None:
            f["lock?"] = "liquidity lock: not found"
        elif lock < 90:
            f["unlocked"] = f"only {lock:.0f}% of the liquidity is locked"
        if c.top10 is not None and c.top10 > 30:
            f["whales"] = f"top 10 wallets hold {c.top10:.0f}%"
        holders = num(report.get("totalHolders"))
        if holders < 100:
            f["empty"] = f"only {holders:.0f} wallets have ever held it"
        linked = linked_wallets(report)
        if linked:
            f["linked"] = f"{linked} early wallets look linked"
    if (c.liquidity or 0) < cfg.min_liquidity_usd:
        f["thin"] = "liquidity: not found" if c.liquidity is None else f"only ${c.liquidity:,.0f} liquidity, so hard to sell"
    if c.twins:
        f["copycats"] = f"{c.twins} other coins share the ticker"
    run = max(c.change24 or 0, c.change7 or 0)
    if run > 300:
        f["ran"] = f"already up {run:,.0f}% this week"
    if c.volume24 < 1000:
        f["dead"] = "almost nobody trades it"
    elif c.volume24 < 10000:
        f["quiet"] = f"only ${c.volume24:,.0f} traded in a day"
    return f


def score(c: Coin, story: Story, match: float, weights: dict[str, float], now: float) -> None:
    run = max(c.change24 or 0, c.change7 or 0)
    early = 10.0 + {"coming": 0, "breaking": 0, "building": -1}[story.stage]
    early -= 6 if run > 300 else 3 if run > 100 else 1 if run > 50 else 0
    early -= 4 if c.market_cap > 5e7 else 3 if c.market_cap > 1e7 else 1 if c.market_cap > 1e6 else 0
    early -= 3 if (c.change24 or 0) < -50 else 0   # the crowd is already leaving
    early -= 4 if "dead" in c.flags else 2 if "quiet" in c.flags else 0  # nobody came
    if story.when and now > day(story.when) + 3 * 86400:
        early -= 4
    serious = len(SERIOUS & c.flags.keys())
    safety = 10 - 4 * serious - 1 * len(c.flags.keys() & {"copycats", "lock?", "quiet", "dead"})
    c.scores = {"event": story.event, "match": match, "early": max(1, early), "safety": max(1, safety)}
    c.average = sum(c.scores[k] * weights[k] for k in FACTORS) / sum(weights[k] for k in FACTORS)


def day(text: str) -> float:
    try:
        return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return float("inf")


class Gecko:
    """Price history. Optional: without it, the 7-day change reads "not found"."""
    BASE = "https://api.geckoterminal.com/api/v2/networks/solana/pools"

    def __init__(self, http: Http):
        self.http, self.limiter, self.off_until = http, Limiter(0.4), 0.0

    async def candles(self, pair: str, unit: str, count: int) -> list[list]:
        if time.time() < self.off_until:
            return []
        try:
            r = await self.http.json(f"{self.BASE}/{pair}/ohlcv/{unit}", limiter=self.limiter, tries=1,
                                     params={"limit": str(count), "currency": "usd"})
            return sorted(r["data"]["attributes"]["ohlcv_list"])
        except (HttpError, KeyError, TypeError) as e:
            if getattr(e, "status", 1) in (0, 403):  # blocked here, so stop asking for a while
                self.off_until = time.time() + 1800
            log.debug("price history: %s", e)
            return []


    async def minutes(self, pair: str, start: float, stop: float) -> list[list]:
        r = await self.http.json(f"{self.BASE}/{pair}/ohlcv/minute", limiter=self.limiter, params={
            "limit": str(min(1000, int((stop - start) / 60) + 2)), "before_timestamp": str(int(stop)), "currency": "usd"})
        rows = ((r.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
        return [c for c in rows if start - 60 <= c[0] <= stop]


class Radar:
    def __init__(self, cfg: RadarCfg, safety: SafetyCfg, store: Store, http: Http, dex: DexScreener, rug: RugCheck):
        self.cfg, self.safety, self.store = cfg, safety, store
        self.dex, self.rug, self.gecko = dex, rug, Gecko(http)
        self.lock = asyncio.Lock()
        store.db.executescript(SCHEMA)

    # -- stories --
    def stories(self) -> list[Story]:
        try:
            out = load_stories(self.cfg.stories)
        except (ValueError, TypeError) as e:
            log.warning("radar: cannot read %s: %s", self.cfg.stories, e)
            out = []
        have = {s.title for s in out}
        return out + [Story(**s) for s in self.store.get("stories", []) if s["title"] not in have]

    def add(self, name: str, why: str = "") -> None:
        saved = [s for s in self.store.get("stories", []) if s["title"] != name]
        self.store.set("stories", saved + [asdict(Story(name, [name], "breaking", why=why, source="you"))])

    def drop(self, name: str) -> bool:
        saved = self.store.get("stories", [])
        kept = [s for s in saved if norm(s["title"]) != norm(name)]
        self.store.set("stories", kept)
        return len(kept) < len(saved)

    # -- coins --
    async def find(self, story: Story, weights: dict[str, float]) -> list[Coin]:
        found: dict[str, tuple[Snapshot, float]] = {}
        tickers: dict[str, set] = collections.defaultdict(set)
        for name in story.names:
            for snap in await self.dex.search(name):
                tickers[norm(snap.symbol)].add(snap.mint)
                m = matches(name, snap)
                old = found.get(snap.mint)
                if m and (not old or (m, snap.liquidity_usd or 0) > (old[1], old[0].liquidity_usd or 0)):
                    found[snap.mint] = (snap, m)
        # The real one is where people trade AND can get out, so rank on both.
        busiest = sorted(found.values(), key=lambda x: -min(x[0].volume_h24, 20 * (x[0].liquidity_usd or 500)))
        return [await self.study(story, s, m, len(tickers[norm(s.symbol)]) - 1, weights)
                for s, m in busiest[:self.cfg.coins_per_story]]

    async def study(self, story: Story, s: Snapshot, match: float, twins: int, weights: dict[str, float]) -> Coin:
        now = time.time()
        c = Coin(s.mint, s.symbol, s.name, story.title, s.price_usd, s.pair, s.created, s.market_cap_usd,
                 s.liquidity_usd, s.volume_h24, s.change_h24, twins=twins)
        try:
            report = await self.rug.report(s.mint)
        except HttpError:
            report = None
        if report:
            if c.liquidity is None and report.get("totalMarketLiquidity") is not None:
                c.liquidity = num(report["totalMarketLiquidity"])
            c.top10 = top10_pct(report) if report.get("topHolders") else None
        candles = await self.gecko.candles(s.pair, "day", 8)
        past = [x for x in candles if x[0] >= now - 8 * 86400]
        if past and num(past[0][1]) > 0:
            c.change7 = 100 * (s.price_usd / num(past[0][1]) - 1)
        c.flags = find_flags(c, report, self.safety)
        score(c, story, match, weights, now)
        return c

    # -- keeping score --
    def rows(self, where: str = "1") -> list[dict]:
        out = [dict(r) for r in self.store.db.execute(f"SELECT * FROM picks WHERE {where} ORDER BY ts DESC")]
        for r in out:
            r["scores"], r["flags"] = json.loads(r["scores"]), json.loads(r["flags"])
        return out

    def record(self, c: Coin, shown: bool) -> None:
        """One open entry per coin. The near misses are followed too, to test the bar itself."""
        old = self.rows("state='open' AND mint=" + repr(re.sub(r"\W", "", c.mint)))
        if old:
            if shown and not old[0]["shown"]:
                self.store.db.execute("DELETE FROM picks WHERE id=?", (old[0]["id"],))
            else:
                return
        now = time.time()
        self.store.db.execute(
            "INSERT INTO picks(mint,pair,symbol,story,ts,price,last,best,checked,shown,average,scores,flags)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (c.mint, c.pair, c.symbol, c.story, now, c.price, c.price, c.price, now, int(shown), c.average,
             json.dumps(c.scores), json.dumps(c.flags)))

    async def settle(self) -> list[dict]:
        """Update every price. A hit doubled within 7 days; everything else is a miss."""
        now, done = time.time(), []
        rows = self.rows(f"ts>{now - 30 * 86400}")
        snaps = await self.dex.snapshots(sorted({r["mint"] for r in rows})) if rows else {}
        for r in rows:
            snap = snaps.get(r["mint"])
            last, best, state = snap.price_usd if snap else 0, r["best"], r["state"]
            if state == "open":
                end = r["ts"] + WEEK
                if now <= end:
                    best = max(best, last)
                # Hourly closing prices also catch a spike while the bot was off.
                if now - r["checked"] > 5400:
                    for x in await self.gecko.candles(r["pair"], "hour", 170):
                        if r["ts"] < x[0] <= end - 3600:
                            best = max(best, num(x[4]))
                state = "hit" if best >= 2 * r["price"] else "miss" if now > end else "open"
                if state != "open":
                    done.append(r | {"state": state})
            self.store.db.execute("UPDATE picks SET last=?,best=?,state=?,checked=? WHERE id=?",
                                  (last, best, state, now, r["id"]))
        return done

    def weights(self) -> dict[str, float]:
        """Trust the parts of the score that told hits from misses, once there is enough to go on."""
        rows = self.rows("state!='open'")
        hits, misses = ([r["scores"] for r in rows if r["state"] == s] for s in ("hit", "miss"))
        if len(rows) < 10 or len(hits) < 3 or len(misses) < 3:
            return dict.fromkeys(FACTORS, 1.0)
        mean = lambda xs, k: sum(x[k] for x in xs) / len(xs)
        return {k: min(1.5, max(0.5, 1 + (mean(hits, k) - mean(misses, k)) / 5)) for k in FACTORS}

    def lessons(self) -> dict:
        done = self.rows("state!='open'")
        count = lambda rows, state: sum(r["state"] == state for r in rows)
        shown, near = [r for r in done if r["shown"]], [r for r in done if not r["shown"]]
        misses = [r for r in done if r["state"] == "miss"]
        common = collections.Counter(k for r in misses for k in r["flags"]).most_common(3)
        examples = {k: v for r in misses for k, v in r["flags"].items()}
        return {"hits": count(shown, "hit"), "picks": len(shown), "near_hits": count(near, "hit"), "near": len(near),
                "misses": len(misses), "common": [(re.sub(r"[\d,.$%]+ ?", "", examples[k]).strip(), n) for k, n in common],
                "weights": self.weights(), "learning": len(done) >= 10}

    # -- one scan --
    async def scan(self) -> dict:
        async with self.lock:
            settled = await self.settle()
            weights, stories = self.weights(), self.stories()
            coins: dict[str, Coin] = {}
            watch, failed = [], 0
            for story in stories:
                try:
                    found = await self.find(story, weights)
                except HttpError as e:
                    log.warning("radar: %s: %s", story.title, e)
                    failed += 1
                    continue
                for c in found:
                    if c.mint not in coins or c.average > coins[c.mint].average:
                        coins[c.mint] = c
                if not found:
                    watch.append(story.title)
            ranked = sorted(coins.values(), key=lambda c: (-c.good, -c.average))
            good = [c for c in ranked if c.good][:3]
            for c in ranked[:3]:
                self.record(c, c in good)
            before = self.store.get("radar", {})
            seen = {s: set(m) for s, m in self.store.get("radar_seen", {}).items()}
            now_seen = {s.title: [c.mint for c in ranked if c.story == s.title] for s in stories}
            new = [f"New story: {s.title}" for s in stories if s.title not in seen] if seen else \
                [f"First scan, {len(stories)} stories"]
            new += [f"First coin found for {t}" for t in before.get("watch", []) if t in seen and now_seen.get(t)]
            new += [f"{r['symbol']} was a {r['state']}" for r in settled if r["shown"]]
            self.store.set("radar_seen", now_seen)
            result = {"ts": time.time(), "last": before.get("ts"), "new": new, "watch": watch, "failed": failed,
                      "checked": len(coins), "top": [self.card(c, stories) for c in good],
                      "near": [self.card(c, stories) for c in ranked if c not in good][:3],
                      "stories": [asdict(s) for s in stories]}
            self.store.set("radar", result)
            fresh = [c for c in good if c.mint not in {x["mint"] for x in before.get("top", [])}]
            for c in fresh:
                log.info("ALERT: News radar: %s scores %.1f out of 10 for %s. That is research, not a sure thing.",
                         re.sub(r"[^\w ]", "", c.symbol), c.average, c.story)
            log.info("radar: %d stories, %d coins checked, %d good", len(stories), len(coins), len(good))
            return result

    @staticmethod
    def card(c: Coin, stories: list[Story]) -> dict:
        s = next(x for x in stories if x.title == c.story)
        worst = sorted(c.flags, key=lambda k: k not in SERIOUS)
        return asdict(c) | {"good": c.good, "why": s.why, "wrong": s.wrong, "ends": s.ends or s.when, "source": s.source,
                            "against": c.flags[worst[0]] if worst else "most coins like this still go to zero"}

    async def run(self) -> None:
        while True:
            last = self.store.get("radar", {}).get("ts", 0)
            await asyncio.sleep(max(20, last + self.cfg.every_min * 60 - time.time()))
            await self.scan()


# ---------- the report ----------
def money(x: float | None) -> str:
    return "not found" if x is None else f"${x:,.0f}"


def pct(x: float | None) -> str:
    return "not found" if x is None else f"{x:+,.0f}%"


def date(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts)) if ts else "not found"


def coin_lines(c: dict) -> list[str]:
    sc = c["scores"]
    return [f"{c['symbol']} ({c['name']})  average {c['average']:.1f}",
            f"  address    {c['mint']}  (found on DexScreener)",
            f"  story      {c['story']}",
            f"  created    {date(c['created'])}   market cap {money(c['market_cap'] or None)}   liquidity {money(c['liquidity'])}",
            f"  24h volume {money(c['volume24'])}   top 10 hold " + ("not found" if c["top10"] is None else f"{c['top10']:.0f}%")
            + f"   24h {pct(c['change24'])}   7 days {pct(c['change7'])}",
            f"  scores     event {sc['event']:.0f}, name {sc['match']:.0f}, early {sc['early']:.0f}, safety {sc['safety']:.0f}",
            f"  red flags  {'; '.join(c['flags'].values()) or 'none found'}"]


def report(r: dict, picks: list[dict], lessons: dict) -> str:
    out = ["1. NEW SINCE THE LAST SCAN" + (f" ({date(r['last'])})" if r["last"] else " (this is the first)")]
    out += [f"  - {x}" for x in r["new"]] or ["  nothing new"]
    out += ["", "2. TOP COINS"]
    if not r["top"]:
        out += ["  Nothing good right now. The closest, which are NOT picks:"]
    for c in r["top"] or r["near"]:
        out += ["  " + x for x in coin_lines(c)]
        if c["good"]:
            out += [f"    why it could jump   {c['why'] or 'not found'}", f"    proves it wrong     {c['wrong'] or 'not found'}",
                    f"    hype likely ends    {c['ends'] or 'not found'}"]
        out += [f"    reason NOT to buy   {c['against']}", ""]
    out += ["3. WATCHLIST"]
    for stage in STAGES:
        for s in (s for s in r["stories"] if s["stage"] == stage):
            tail = "  (no coin yet)" if s["title"] in r["watch"] else ""
            out += [f"  {stage.upper():<9}{s['when'] or '':<11}{s['title']}: {', '.join(s['names'])}{tail}"]
    out += ["", "4. SCOREBOARD"]
    shown = [p for p in picks if p["shown"]]
    out += [f"  {time.strftime('%Y-%m-%d', time.gmtime(p['ts']))}  {p['symbol']:<12} picked at ${p['price']:.6g}   now "
            + (f"${p['last']:.6g}" if p["last"] else "not found") + f"   {p['state']}" for p in shown] or ["  No picks yet."]
    if lessons["picks"]:
        out += [f"  hit rate {lessons['hits']} of {lessons['picks']}"]
    if lessons["near"]:
        out += [f"  coins I turned down that doubled anyway: {lessons['near_hits']} of {lessons['near']}"]
    if lessons["common"]:
        out += ["  misses had in common: " + ", ".join(f"{k} ({n}x)" for k, n in lessons["common"])]
    w = lessons["weights"]
    out += ["  scoring now: " + ", ".join(f"{k} x{w[k]:.1f}" for k in FACTORS)
            + ("" if lessons["learning"] else "  (equal until 10 results are in)")]
    if r["failed"]:
        out += [f"  {r['failed']} stories could not be checked this time"]
    return "\n".join(out)
