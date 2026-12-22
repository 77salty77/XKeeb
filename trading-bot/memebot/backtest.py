"""Replay past ideas against what the price did next, with the bot's real selling rules and costs.

Every idea the bot had is replayed, also the ones it skipped, so nothing is picked with hindsight.
Prices are one-minute candles, so a result is an estimate: good at spotting a losing plan, not
precise enough to promise a winning one.
"""
from __future__ import annotations

import asyncio
import bisect
import itertools
import json
import logging
import statistics
import time
from dataclasses import dataclass, replace

from . import exits
from .config import LAMPORTS, Config, Exits, Risk
from .learner import LUCKY
from .models import Position
from .net import HttpError, Limiter
from .radar import Gecko
from .services import DexScreener
from .store import Store

log = logging.getLogger("memebot.backtest")
SCHEMA = "CREATE TABLE IF NOT EXISTS prices(mint TEXT, start REAL, stop REAL, rows TEXT, PRIMARY KEY(mint, start));"
POOL_FEE = 0.0125    # what a pump.fun style pool keeps of each trade; candles do not show it
BUY_DELAY_S = 5      # the safety checks take a few seconds
STEP_S = 5           # how often the running bot looks at a price
ENOUGH = 30          # fewer trades than this prove nothing
# Not about the coin: the bot had no money, or was already in it.
MONEY_REASONS = ("daily loss limit", "not enough free money", "too many open", "stopped by you",
                 "the account is too small", "total loss limit", "benched")


@dataclass
class Idea:
    ts: float
    mint: str
    strategy: str
    wanted: bool     # the bot bought it, or would have with money to spare
    real: float | None = None   # what the practice trade really returned


@dataclass
class Trade:
    idea: Idea
    gain: float      # after all costs, as a share of what was put in
    reason: str
    minutes: float


class Prices:
    """Price at any second, drawn through each minute's open, low, high and close."""

    def __init__(self, rows: list[list]):
        self.t: list[float] = []
        self.p: list[float] = []
        for ts, o, h, l, c, *_ in sorted(rows):
            middle = (l, h) if c >= o else (h, l)
            for i, price in enumerate((o, *middle, c)):
                self.t.append(ts + i * 19.99)
                self.p.append(price)

    def at(self, ts: float) -> float | None:
        i = bisect.bisect_right(self.t, ts)
        if i == 0:
            return None
        if i == len(self.t) or i % 4 == 0:   # nobody traded in between, so the price stood still
            return self.p[i - 1]
        a, b = self.t[i - 1], self.t[i]
        return self.p[i - 1] + (self.p[i] - self.p[i - 1]) * (ts - a) / (b - a)


def replay(prices: Prices, idea: Idea, rules: Exits, risk: Risk, size: float) -> Trade | None:
    """One trade of `size` lamports, sold by the same rules the running bot uses."""
    now = idea.ts + BUY_DELAY_S
    entry = prices.at(now)
    if not entry:
        return None
    slip, pool = 1 - risk.paper_slippage_pct / 100, 1 - POOL_FEE
    whole = 10 ** 12
    p = Position(0, idea.mint, idea.strategy, "", 1, "open", int(size), whole, whole, 0,
                 round((risk.network_fee_sol + risk.token_account_rent_sol) * LAMPORTS),
                 now, None, 1.0, 0, 0, "", "")
    opened, reason = now, ""
    while p.qty:
        now += STEP_S
        multiple = prices.at(now) / entry * slip * pool * pool
        part, why = exits.decide(p, multiple, now, rules)
        p.peak = max(p.peak, multiple)
        if part:
            qty = p.qty if part >= 0.99 else int(p.qty * part)
            p.proceeds += round(size * qty / whole * multiple * slip)
            p.fees += round(risk.network_fee_sol * LAMPORTS)
            p.qty -= qty
            p.tp_done, reason = max(p.tp_done, int(why == "take-profit")), why
    return Trade(idea, (p.proceeds - p.cost - p.fees) / p.cost, reason, (now - opened) / 60)


def ideas(store: Store, cooldown_s: float) -> list[Idea]:
    real = {(p.mint, round(p.opened / 60)): p.pnl / p.cost for p in store._positions("status='closed' AND cost>0")}
    out: list[Idea] = []
    last: dict[str, float] = {}
    for ts, mint, strategy, result in store.db.execute("SELECT ts,mint,strategy,result FROM decisions ORDER BY ts"):
        bought = " BUY " in result
        if ts - last.get(mint, 0) < cooldown_s and not bought:
            continue
        last[mint] = ts
        got = next((real[k] for d in (0, -1, 1) if (k := (mint, round(ts / 60) + d)) in real), None) if bought else None
        out.append(Idea(ts, mint, strategy, bought or any(r in result for r in MONEY_REASONS), got))
    return out


async def history(gecko: Gecko, dex: DexScreener, store: Store, idea: Idea, stop: float) -> list[list]:
    """Minute candles from just before the idea until `stop`, kept so a second run asks nothing."""
    start = idea.ts - 600
    row = store.db.execute("SELECT rows FROM prices WHERE mint=? AND start<=? AND stop>=?",
                           (idea.mint, start + 60, stop - 60)).fetchone()
    if row:
        return json.loads(row[0])
    busiest: dict[float, list] = {}
    # A coin moves to a new pool when it graduates. Each minute counts where it traded most.
    pools = [p.pair for p in await dex.pools(idea.mint) if p.created < stop]
    for pool in pools[:2]:
        for c in await gecko.minutes(pool, start, stop):
            if c[0] not in busiest or c[5] > busiest[c[0]][5]:
                busiest[c[0]] = c
    rows = [busiest[t] for t in sorted(busiest)]
    if rows:
        store.db.execute("INSERT OR REPLACE INTO prices VALUES(?,?,?,?)", (idea.mint, start, stop, json.dumps(rows)))
    return rows


@dataclass
class Score:
    n: int = 0
    wins: int = 0
    mean: float = 0.0
    without_best: float = 0.0

    @property
    def text(self) -> str:
        return f"{self.n} trades, {self.wins} won, average {self.mean:+.0%}, without the {LUCKY} best {self.without_best:+.0%}"


def score(trades: list[Trade]) -> Score:
    g = sorted(t.gain for t in trades)
    if not g:
        return Score()
    rest = g[:-LUCKY]
    return Score(len(g), sum(x > 0 for x in g), statistics.mean(g), statistics.mean(rest) if rest else min(g))


def variants(now: Exits) -> list[Exits]:
    """Other selling rules to try. A short list on purpose: try hundreds and one wins by luck."""
    return [now] + [replace(now, stop_loss_pct=s, take_profit_pct=t, trail_pct=r, max_hold_min=h)
                    for s, t, r, h in itertools.product((15, 30, 50), (25, 80, 200), (15, 30), (5, 30))
                    if h <= now.max_hold_min]


class Backtest:
    def __init__(self, cfg: Config, store: Store, http):
        self.cfg, self.store, self.gecko, self.dex = cfg, store, Gecko(http), DexScreener(http)
        self.gecko.limiter = Limiter(1 / 7)  # the free service allows about 10 requests a minute
        store.db.executescript(SCHEMA)

    async def run(self, progress=lambda done, total: None) -> dict:
        c, now = self.cfg, time.time()
        # Replay at the smallest size the bot trades: what a small account really pays in fees.
        size = max(0.01, (2 * c.risk.network_fee_sol + c.risk.token_account_rent_sol) / (c.risk.max_fee_pct / 100)) * LAMPORTS
        todo = [i for i in ideas(self.store, c.risk.reentry_cooldown_min * 60)
                if now - i.ts > 60 * c.strategy(i.strategy).exits.max_hold_min + 120]
        prices: list[tuple[Idea, Prices]] = []
        for n, i in enumerate(todo, 1):
            progress(n, len(todo))
            stop = i.ts + 60 * c.strategy(i.strategy).exits.max_hold_min + 120
            try:
                rows = await history(self.gecko, self.dex, self.store, i, stop)
            except HttpError as e:
                log.debug("no history for %s: %s", i.mint, e)
                continue
            if rows and rows[0][0] <= i.ts:
                prices.append((i, Prices(rows)))
        # Thousands of replays take seconds. On its own thread, a stop-loss elsewhere never waits for it.
        out = {"ts": now, "ideas": len(todo), "missing": len(todo) - len(prices), "size": size / LAMPORTS,
               "strategies": await asyncio.to_thread(compare, c, prices, size)}
        self.store.set("backtest", out)
        return out


def compare(c: Config, prices: list[tuple[Idea, Prices]], size: float) -> dict:
    out = {}
    for name in dict.fromkeys(i.strategy for i, _ in prices):
        rules = c.strategy(name).exits
        mine = [(i, p) for i, p in prices if i.strategy == name]
        good = [(i, p) for i, p in mine if i.wanted]

        def play(ex: Exits, some) -> list[Trade]:
            return [t for i, p in some if (t := replay(p, i, ex, c.risk, size))]
        taken = play(rules, good)
        checked = [t for t in taken if t.idea.real is not None]
        row = {"now": vars(score(taken)), "refused": vars(score(play(rules, [x for x in mine if not x[0].wanted]))),
               "check": {"n": len(checked), "replay": statistics.mean(t.gain for t in checked),
                         "real": statistics.mean(t.idea.real for t in checked)} if checked else None}
        if len(good) >= ENOUGH:
            # Choose on the older ideas, judge on the newer ones it never saw.
            cut = len(good) * 6 // 10
            best = max(variants(rules), key=lambda ex: score(play(ex, good[:cut])).without_best)
            row["best"] = {"rules": vars(best), "chosen_on": vars(score(play(best, good[:cut]))),
                           "then": vars(score(play(best, good[cut:]))), "now_then": vars(score(play(rules, good[cut:])))}
        out[name] = row
    return out


def benched(store: Store, strategy: str) -> bool:
    """A strategy that loses in the replay stops buying. Its ideas are still recorded and
    replayed, so it comes back by itself if it starts working."""
    row = (store.get("backtest") or {}).get("strategies", {}).get(strategy)
    return bool(row) and row["now"]["n"] >= ENOUGH and row["now"]["mean"] <= 0


async def keep_testing(cfg: Config, store: Store, http) -> None:
    every = cfg.learning.backtest_every_h * 3600
    while every:
        last = (store.get("backtest") or {"ts": time.time() - every + 7200})["ts"]  # first one after two hours
        await asyncio.sleep(max(60, last + every - time.time()))
        r = await Backtest(cfg, store, http).run()
        out = [k for k in r["strategies"] if benched(store, k)]
        log.info("replayed %d past ideas%s", r["ideas"] - r["missing"],
                 f"; benched because they lose: {', '.join(out)}" if out else "")


def verdict(s: Score) -> str:
    if s.n < ENOUGH:
        return f"too few trades to judge, it needs {ENOUGH}"
    if s.mean <= 0:
        return "it loses money, so it is benched"
    if s.without_best <= 0:
        return "only a few lucky trades keep it up"
    return "it made money in the replay, which is not a promise"


def report(r: dict) -> str:
    if not r["strategies"]:
        return "No past ideas with a price history yet. Let the bot run in practice mode for a few hours first."
    lines = [f"Replayed {r['ideas'] - r['missing']} past ideas at {r['size']:.3f} SOL each, costs included"
             + (f" ({r['missing']} had no price history)" if r["missing"] else "") + "."]
    for name, s in r["strategies"].items():
        now, no = Score(**s["now"]), Score(**s["refused"])
        lines.append(f"\n{name.upper()}: {verdict(now)}.\n  as it trades today   {now.text}")
        if no.n:
            lines.append(f"  coins it turned down {no.text}")
        if s["check"]:
            lines.append(f"  honesty check: the same {s['check']['n']} trades averaged {s['check']['real']:+.0%} in "
                         f"practice and {s['check']['replay']:+.0%} in this replay")
        if "best" in s:
            b, x = s["best"], s["best"]["rules"]
            lines.append(f"  best other selling rules: stop {x['stop_loss_pct']:g}%, target {x['take_profit_pct']:g}%, "
                         f"trail {x['trail_pct']:g}%, {x['max_hold_min']:g} min\n    chosen on older ideas: "
                         f"{Score(**b['chosen_on']).text}\n    on newer ideas it had not seen: {Score(**b['then']).text}"
                         f"\n    today's rules on those: {Score(**b['now_then']).text}")
    return "\n".join(lines)
