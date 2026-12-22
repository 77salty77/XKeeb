"""Finds wallets worth following: people seen trading trending coins, then graded on their record."""
from __future__ import annotations

import logging
import time

from .chain import Grade, grade, history, parse_swap
from .net import HttpError
from .services import DexScreener, Jupiter, Rpc

log = logging.getLogger("memebot.discover")
QUICK = 60          # transactions read before deciding whether a full check is worthwhile
MAX_PER_DAY = 300   # transactions a day; busier wallets are bots


def human_pace(sigs: list[dict]) -> bool:
    """Cheap test on one page of signatures, to skip bots before reading any trades."""
    times = [s["blockTime"] for s in sigs if s.get("blockTime")]
    if len(times) < 30:
        return False  # too little history to judge
    return len(times) / max((max(times) - min(times)) / 86400, 1 / 24) <= MAX_PER_DAY


def promising(g: Grade) -> bool:
    return (g.trades >= 6 and g.realized_sol - g.stuck_sol > 0 and g.median_hold_min >= 1
            and g.trades_per_day <= 200 and g.unexplained_sells <= max(3, g.trades / 4))


async def traders_of(rpc: Rpc, pool: str, mint: str, sol_usd: float, sample: int = 25) -> list[str]:
    sigs = [s for s in await rpc.signatures(pool, 200) if not s.get("err")]
    found = []
    for s in sigs[::max(1, len(sigs) // sample)][:sample]:
        tx = await rpc.transaction(s["signature"])
        if not tx:
            continue
        # Any signer, not just the first: apps such as fomo often pay the fee for the user.
        for key in tx["transaction"]["message"]["accountKeys"]:
            if isinstance(key, dict) and key.get("signer"):
                swap = parse_swap(tx, key["pubkey"], sol_usd)
                if swap and swap.mint == mint and swap.lamports >= 1e8:
                    found.append(key["pubkey"])
    return found


async def find(rpc: Rpc, jup: Jupiter, dex: DexScreener, transactions: int, seconds: float,
               want: int = 5, extra: list[str] = ()) -> list[tuple[str, Grade]]:
    deadline, price = time.time() + seconds, await jup.sol_usd()
    snaps = await dex.snapshots(list(dict.fromkeys([*await dex.trending(), *extra])))
    pools = sorted((s for s in snaps.values() if s.pair and (s.liquidity_usd or 0) > 30000),
                   key=lambda s: -s.volume_m5)
    good: list[tuple[str, Grade]] = []
    seen: set[str] = set()
    for snap in pools:
        if time.time() > deadline or len(good) >= want:
            break
        try:
            wallets = await traders_of(rpc, snap.pair, snap.mint, price)
        except HttpError as e:
            log.warning("%s", e)
            continue
        log.info("%s: %d traders", snap.symbol, len(set(wallets)))
        for w in dict.fromkeys(wallets):
            if w in seen or time.time() > deadline or len(good) >= want:
                continue
            seen.add(w)
            try:
                if not human_pace(await rpc.signatures(w, 1000)):
                    continue
                if not promising(grade(await history(rpc, w, QUICK, price), time.time())):
                    continue
                g = grade(await history(rpc, w, transactions, price), time.time())
            except HttpError as e:
                log.warning("%s", e)
                continue
            log.info("%s: %s", w, "PASSED" if g.ok else "; ".join(g.reasons))
            if g.ok:
                good.append((w, g))
    log.info("looked at %d wallets, %d passed", len(seen), len(good))
    return sorted(good, key=lambda x: x[1].realized_sol - x[1].stuck_sol, reverse=True)
