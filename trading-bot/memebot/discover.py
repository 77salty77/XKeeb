"""Finds wallets worth following: people seen trading trending coins, then graded on their record."""
from __future__ import annotations

import asyncio
import logging
import time

from .chain import Grade, grade, history, judge, parse_swap
from .models import Snapshot
from .net import HttpError
from .services import DexScreener, Jupiter, Rpc

log = logging.getLogger("memebot.discover")
QUICK = 40          # transactions read before deciding whether a full check is worthwhile
MAX_PER_DAY = 300   # transactions a day; busier wallets are bots


def human_pace(sigs: list[dict]) -> bool:
    """Cheap test on one page of signatures, to skip bots before reading any trades."""
    times = [s["blockTime"] for s in sigs if s.get("blockTime")]
    if len(times) < 30:
        return False  # too little history to judge
    return len(times) / max((max(times) - min(times)) / 86400, 1 / 24) <= MAX_PER_DAY


def organic(s: Snapshot) -> bool:
    """Bots fake popularity with thousands of tiny trades; people trade real amounts."""
    trades = s.buys_m5 + s.sells_m5
    return (s.liquidity_usd or 0) > 15000 and trades >= 5 and s.volume_m5 / trades >= 25


def promising(g: Grade) -> bool:
    return (g.trades >= 5 and g.realized_sol - g.stuck_sol > 0 and g.median_hold_min >= 1
            and g.trades_per_day <= 200 and (g.unexplained_sells <= 3 or g.unexplained_share <= 0.25))


async def traders_of(rpc: Rpc, pool: str, mint: str, sol_usd: float, sample: int = 16) -> list[str]:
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


async def examine(rpc: Rpc, dex: DexScreener, wallet: str, transactions: int, price: float) -> Grade | None:
    """A short look first, and the full record only if that is good."""
    if not human_pace(await rpc.signatures(wallet, 1000)):
        return None
    cache: dict = {}
    first = grade(await history(rpc, wallet, QUICK, price, cache), time.time())
    if not promising(first):
        log.info("%s: no (%d trades, %+.2f SOL)", wallet, first.trades, first.realized_sol - first.stuck_sol)
        return None
    log.info("%s: looks good, reading more", wallet)
    g = await judge(rpc, dex, wallet, transactions, price, cache)
    log.info("%s: %s", wallet, "PASSED" if g.ok else "; ".join(g.reasons))
    return g if g.ok else None


async def find(rpc: Rpc, jup: Jupiter, dex: DexScreener, transactions: int, seconds: float,
               want: int = 5, extra: list[str] = ()) -> list[tuple[str, Grade]]:
    deadline, price = time.time() + seconds, await jup.sol_usd()
    good: list[tuple[str, Grade]] = []
    seen: set[str] = set()

    def done() -> bool:
        return time.time() > deadline or len(good) >= want

    while not done():
        round_start = time.time()
        try:
            snaps = await dex.snapshots(list(dict.fromkeys([*await dex.trending(), *extra])))
        except HttpError as e:
            log.warning("%s", e)
            snaps = {}
        pools = sorted((s for s in snaps.values() if s.pair and organic(s)), key=lambda s: -s.volume_m5)
        log.info("searching %d coins: %s", len(pools), ", ".join(s.symbol for s in pools))
        for snap in pools:
            if done():
                break
            try:
                wallets = [w for w in dict.fromkeys(await traders_of(rpc, snap.pair, snap.mint, price))
                           if w not in seen]
            except HttpError as e:
                log.warning("%s", e)
                continue
            log.info("%s: %d new traders", snap.symbol, len(wallets))
            for w in wallets:
                if done():
                    break
                seen.add(w)
                try:
                    if g := await examine(rpc, dex, w, transactions, price):
                        good.append((w, g))
                except HttpError as e:
                    log.warning("%s", e)
        if not done():
            await asyncio.sleep(max(0, 60 - (time.time() - round_start)))
    log.info("looked at %d wallets, %d passed", len(seen), len(good))
    return sorted(good, key=lambda x: x[1].realized_sol - x[1].stuck_sol, reverse=True)
