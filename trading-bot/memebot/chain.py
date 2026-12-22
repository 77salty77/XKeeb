"""Turn raw Solana transactions into 'wallet bought X', and grade a wallet's record."""
from __future__ import annotations

import asyncio
import statistics
import time
from dataclasses import asdict, dataclass

from solders.pubkey import Pubkey

from .config import LAMPORTS
from .learner import LUCKY
from .net import HttpError
from .services import MONEY, STABLES, USDC, WSOL, Jupiter, NoRoute, Rpc

PAUSE_S = 20
SAMPLE = 25
# What someone who copies a trade is up against: seconds behind, price already gone, all costs.
COPY_DELAY_S = 15
COPY_CHASE = 0.12
COPY_COST = 0.075
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
ATA_PROGRAM = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"


@dataclass
class Swap:
    side: str          # buy / sell
    mint: str
    qty: int           # raw token units
    lamports: float    # money side, stablecoins converted at sol_usd
    fraction: float    # share of the wallet's holding that was sold
    ts: float


def parse_swap(tx: dict | None, wallet: str, sol_usd: float) -> Swap | None:
    """None for anything that is not a plain money <-> one token trade by `wallet`."""
    meta = (tx or {}).get("meta")
    if not meta or meta.get("err"):
        return None
    keys = tx["transaction"]["message"]["accountKeys"]
    keys = [k["pubkey"] if isinstance(k, dict) else k for k in keys]
    before: dict[str, int] = {}
    after: dict[str, int] = {}
    for target, rows in ((before, meta.get("preTokenBalances")), (after, meta.get("postTokenBalances"))):
        for b in rows or []:
            if b.get("owner") == wallet:
                target[b["mint"]] = target.get(b["mint"], 0) + int(b["uiTokenAmount"]["amount"])
    delta = {m: after.get(m, 0) - before.get(m, 0) for m in before.keys() | after.keys()}
    tokens = {m: d for m, d in delta.items() if m not in MONEY and d}
    if len(tokens) != 1:
        return None
    lamports = float(delta.get(WSOL, 0))
    if wallet in keys:
        i = keys.index(wallet)
        lamports += meta["postBalances"][i] - meta["preBalances"][i]
        if i == 0:
            lamports += meta.get("fee", 0)
    if sol_usd > 0:
        lamports += sum(delta.get(m, 0) for m in STABLES) / 1e6 / sol_usd * LAMPORTS
    (mint, qty), = tokens.items()
    # Below this it is rent or fees: a transfer or airdrop, not a trade.
    if abs(lamports) < 0.005 * LAMPORTS or (qty > 0) == (lamports > 0):
        return None
    held = before.get(mint, 0)
    return Swap("buy" if qty > 0 else "sell", mint, abs(qty), abs(lamports),
                abs(qty) / held if qty < 0 and held else 0.0, float(tx.get("blockTime") or 0))


@dataclass
class Grade:
    ok: bool
    reasons: list[str]
    trades: int
    tokens_closed: int
    win_rate: float
    realized_sol: float
    stuck_sol: float          # money lost on coins still held, at today's price
    unsold_gain_sol: float    # shown, but not counted as profit: it can still vanish
    best_token_share: float   # share of gross profit from the single best token
    median_hold_min: float
    trades_per_day: float
    unexplained_sells: int    # sold tokens never seen being bought
    unexplained_share: float  # the same as a share of everything they sold
    copied: int = 0           # trades someone 15 seconds behind could still have copied
    copy_gain: float = 0.0    # what those would have returned on average, after costs

    def dict(self) -> dict:
        return asdict(self)


def copy_gains(swaps: list[Swap]) -> list[float]:
    """What a copier would have made on each finished trade, buying late and selling when they sold.

    Some traders win only because the price jumps the moment they buy. Whoever follows pays the
    jumped price, so a great record can still be a losing one to copy.
    """
    out: list[float] = []
    runs: dict[str, tuple[list[Swap], int, int]] = {}  # mint -> trades since the first buy, bought, left
    for s in sorted(swaps, key=lambda s: s.ts):
        run, bought, left = runs.get(s.mint, ([], 0, 0))
        if s.side == "buy":
            runs[s.mint] = (run + [s], bought + s.qty, left + s.qty)
            continue
        if not run:
            continue
        run, left = run + [s], left - s.qty
        if left > 0.02 * bought:
            runs[s.mint] = (run, bought, left)
            continue
        del runs[s.mint]
        moment = run[0].ts + COPY_DELAY_S
        before, after = [x for x in run if x.ts <= moment][-1], [x for x in run if x.ts > moment]
        sells = [x for x in after if x.side == "sell"]
        if not sells:
            continue  # they were out before a copier was in
        price = lambda x: x.lamports / x.qty
        share = (moment - before.ts) / (after[0].ts - before.ts)
        paid = price(before) + (price(after[0]) - price(before)) * share
        if paid > price(run[0]) * (1 + COPY_CHASE):
            continue  # the bot refuses to chase this far
        out.append(sum(x.lamports for x in sells) / sum(x.qty for x in sells) / paid - 1 - COPY_COST)
    return sorted(out)


def grade(swaps: list[Swap], now: float, worth: dict[str, float] | None = None) -> Grade:
    """Average-cost accounting per token. Pessimistic on purpose.

    `worth` is what unsold coins would fetch now, in lamports. One without a price that has
    not moved for a day counts as lost.
    """
    worth = worth or {}
    swaps = sorted(swaps, key=lambda s: s.ts)
    held: dict[str, list[float]] = {}  # mint -> [qty, cost, first buy time, last trade time]
    pnl: dict[str, float] = {}
    holds, unexplained, sold, mystery = [], 0, 0.0, 0.0
    for s in swaps:
        if s.side == "buy":
            h = held.setdefault(s.mint, [0, 0, s.ts, s.ts])
            if h[0] <= 0:
                h[2] = s.ts
            h[0], h[1], h[3] = h[0] + s.qty, h[1] + s.lamports, s.ts
            continue
        h = held.get(s.mint)
        sold += s.lamports
        if not h or h[0] <= 0:
            unexplained += 1
            mystery += s.lamports
            continue
        part = min(1.0, s.qty / h[0])
        covered = min(1.0, h[0] / s.qty)  # proceeds of tokens not seen bought don't count
        pnl[s.mint] = pnl.get(s.mint, 0) + s.lamports * covered - h[1] * part
        holds.append((s.ts - h[2]) / 60)
        h[0], h[1], h[3] = h[0] * (1 - part), h[1] * (1 - part), s.ts
    realized = sum(pnl.values()) / LAMPORTS
    results = [worth.get(m, 0) - h[1] for m, h in held.items()
               if h[0] > 0 and (m in worth or now - h[3] > 86400)]
    stuck = -sum(x for x in results if x < 0) / LAMPORTS
    unsold_gain = sum(x for x in results if x > 0) / LAMPORTS
    gains = [v for v in pnl.values() if v > 0]
    best = max(gains) / sum(gains) if gains else 0.0
    days = max((swaps[-1].ts - swaps[0].ts) / 86400, 1 / 24) if swaps else 1
    g = Grade(True, [], len(swaps), len(pnl), len(gains) / len(pnl) if pnl else 0.0, realized, stuck,
              unsold_gain, best, statistics.median(holds) if holds else 0.0, len(swaps) / days, unexplained,
              mystery / sold if sold else 0.0)
    if g.tokens_closed < 10:
        g.reasons.append(f"only {g.tokens_closed} finished tokens, need 10")
    if realized - stuck <= 0:
        g.reasons.append(f"not profitable: {realized:+.2f} SOL realized, {stuck:.2f} SOL lost on unsold coins")
    if best > 0.6 and g.tokens_closed:
        g.reasons.append(f"{best:.0%} of profit is one lucky token")
    if g.median_hold_min < 1 and holds:
        g.reasons.append("holds under a minute: a bot you cannot keep up with")
    if g.trades_per_day > 200:
        g.reasons.append(f"{g.trades_per_day:.0f} trades/day: a bot, not a person")
    if unexplained > 3 and g.unexplained_share > 0.25:
        g.reasons.append(f"{g.unexplained_share:.0%} of what they sold was never seen being bought: "
                         "older coins, or given to them")
    gains = copy_gains(swaps)
    g.copied, g.copy_gain = len(gains), statistics.mean(gains) if gains else 0.0
    if g.tokens_closed >= 10:
        if len(gains) < 5:
            g.reasons.append("too fast to copy: the price has run or they are out again within seconds")
        elif g.copy_gain <= 0:
            g.reasons.append(f"copying them loses: {g.copy_gain:+.0%} a trade when {COPY_DELAY_S} seconds behind, after costs")
        elif sum(gains[:-LUCKY]) <= 0:
            g.reasons.append(f"copying them only pays thanks to {LUCKY} lucky trades")
    g.ok = not g.reasons
    return g


async def patiently(call, *args, **kw):
    """Free servers cut off long reads. Wait and carry on instead of losing the whole record."""
    for _ in range(8):
        try:
            return await call(*args, **kw)
        except HttpError as e:
            if e.status not in (0, 429) and e.status < 500:
                raise
            await asyncio.sleep(PAUSE_S)
    return await call(*args, **kw)


def money_account(wallet: str, mint: str) -> str:
    seeds = [bytes(Pubkey.from_string(x)) for x in (wallet, TOKEN_PROGRAM, mint)]
    return str(Pubkey.find_program_address(seeds, Pubkey.from_string(ATA_PROGRAM))[0])


async def pages(rpc: Rpc, address: str, since: float, most: int = 10_000) -> list[dict]:
    """Successful transactions, newest first, back to `since`."""
    out: list[dict] = []
    before = None
    while len(out) < most:
        page = await patiently(rpc.signatures, address, 1000, before=before)
        out += page
        if len(page) < 1000 or (page[-1].get("blockTime") or 0) < since:
            break
        before = page[-1]["signature"]
    return [s for s in out if not s.get("err") and (s.get("blockTime") or since) >= since]


async def history(rpc: Rpc, wallet: str, count: int, sol_usd: float, cache: dict | None = None,
                  days: float = 30) -> list[Swap]:
    """The wallet's latest trades, reading at most `count` likely ones from the last `days`.

    Known traders are flooded with spam coins. A real trade touches the wallet and its USDC or
    wrapped-SOL account together, which spam does not, so only those are read. Some apps pay
    in plain SOL, so a sample of the rest is checked too; if it holds trades, everything is read.
    `cache` lets a longer second look reuse what a shorter first look already read.
    """
    cache = {} if cache is None else cache

    async def read(sigs: list[str]) -> list[Swap]:
        for sig in sigs:
            if sig not in cache:
                cache[sig] = parse_swap(await patiently(rpc.transaction, sig), wallet, sol_usd)
        return [cache[s] for s in sigs if cache[s]]

    everything = [s["signature"] for s in await pages(rpc, wallet, time.time() - days * 86400)]
    if len(everything) <= count:
        return await read(everything)
    since = time.time() - days * 86400
    money: set[str] = set()
    for mint in (USDC, WSOL):
        money |= {s["signature"] for s in await pages(rpc, money_account(wallet, mint), since)}
    likely = [s for s in everything if s in money]
    rest = [s for s in everything if s not in money]
    if await read(rest[::max(1, len(rest) // SAMPLE)][:SAMPLE]):
        return await read(everything[:count])
    return await read(likely[:count])


async def judge(rpc: Rpc, jup: Jupiter, wallet: str, count: int, sol_usd: float,
                cache: dict | None = None) -> Grade:
    """Read a wallet's trades, price what it has not sold, and grade it."""
    swaps = await history(rpc, wallet, count, sol_usd, cache)
    left: dict[str, int] = {}
    for s in sorted(swaps, key=lambda s: s.ts):
        left[s.mint] = max(0, left.get(s.mint, 0) + (s.qty if s.side == "buy" else -s.qty))
    worth = {}
    for mint, qty in left.items():
        if qty:
            try:  # a real offer for the whole bag, so a thin pool shows as the loss it is
                worth[mint] = (await patiently(jup.order, mint, WSOL, qty)).amount_out
            except NoRoute:
                worth[mint] = 0
    return grade(swaps, time.time(), worth)
