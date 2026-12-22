"""Turn raw Solana transactions into 'wallet bought X', and grade a wallet's record."""
from __future__ import annotations

import asyncio
import statistics
from dataclasses import asdict, dataclass

from .config import LAMPORTS
from .net import HttpError
from .services import MONEY, STABLES, WSOL, Rpc

PAUSE_S = 20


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
    stuck_sol: float          # cost of bags held over a day, counted as lost
    best_token_share: float   # share of gross profit from the single best token
    median_hold_min: float
    trades_per_day: float
    unexplained_sells: int    # sold tokens never seen being bought

    def dict(self) -> dict:
        return asdict(self)


def grade(swaps: list[Swap], now: float) -> Grade:
    """Average-cost accounting per token. Pessimistic on purpose."""
    swaps = sorted(swaps, key=lambda s: s.ts)
    held: dict[str, list[float]] = {}  # mint -> [qty, cost, first buy time, last trade time]
    pnl: dict[str, float] = {}
    holds, unexplained = [], 0
    for s in swaps:
        if s.side == "buy":
            h = held.setdefault(s.mint, [0, 0, s.ts, s.ts])
            if h[0] <= 0:
                h[2] = s.ts
            h[0], h[1], h[3] = h[0] + s.qty, h[1] + s.lamports, s.ts
            continue
        h = held.get(s.mint)
        if not h or h[0] <= 0:
            unexplained += 1
            continue
        part = min(1.0, s.qty / h[0])
        covered = min(1.0, h[0] / s.qty)  # proceeds of tokens not seen bought don't count
        pnl[s.mint] = pnl.get(s.mint, 0) + s.lamports * covered - h[1] * part
        holds.append((s.ts - h[2]) / 60)
        h[0], h[1], h[3] = h[0] * (1 - part), h[1] * (1 - part), s.ts
    realized = sum(pnl.values()) / LAMPORTS
    stuck = sum(h[1] for h in held.values() if h[0] > 0 and now - h[3] > 86400) / LAMPORTS
    gains = [v for v in pnl.values() if v > 0]
    best = max(gains) / sum(gains) if gains else 0.0
    days = max((swaps[-1].ts - swaps[0].ts) / 86400, 1 / 24) if swaps else 1
    g = Grade(True, [], len(swaps), len(pnl), len(gains) / len(pnl) if pnl else 0.0, realized, stuck,
              best, statistics.median(holds) if holds else 0.0, len(swaps) / days, unexplained)
    if g.tokens_closed < 10:
        g.reasons.append(f"only {g.tokens_closed} finished tokens, need 10")
    if realized - stuck <= 0:
        g.reasons.append(f"not profitable: {realized:+.2f} SOL realized, {stuck:.2f} SOL in dead bags")
    if best > 0.6 and g.tokens_closed:
        g.reasons.append(f"{best:.0%} of profit is one lucky token")
    if g.median_hold_min < 1 and holds:
        g.reasons.append("holds under a minute: a bot you cannot keep up with")
    if g.trades_per_day > 200:
        g.reasons.append(f"{g.trades_per_day:.0f} trades/day: a bot, not a person")
    if unexplained > max(3, 0.25 * len(swaps)):
        g.reasons.append(f"sold {unexplained} times without a visible buy: may be an insider")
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


async def history(rpc: Rpc, wallet: str, count: int, sol_usd: float,
                  cache: dict | None = None) -> list[Swap]:
    """`cache` lets a longer second look reuse what a shorter first look already read."""
    cache = {} if cache is None else cache
    sigs: list[dict] = []
    while len(sigs) < count:
        page = await patiently(rpc.signatures, wallet, min(1000, count - len(sigs)),
                               before=sigs[-1]["signature"] if sigs else None)
        if not page:
            break
        sigs += page
    swaps = []
    for s in sigs:
        if not s.get("err"):
            sig = s["signature"]
            if sig not in cache:
                cache[sig] = parse_swap(await patiently(rpc.transaction, sig), wallet, sol_usd)
            if cache[sig]:
                swaps.append(cache[sig])
    return swaps
