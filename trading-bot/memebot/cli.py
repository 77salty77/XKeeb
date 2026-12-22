from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

from .config import LAMPORTS, ConfigError, load_config, load_secrets
from .learner import Learner
from .net import Http, HttpError
from .store import Store, day_start


def fmt(lamports: float) -> str:
    return f"{lamports / LAMPORTS:+.4f}"


def status(cfg, store: Store) -> None:
    flags = [f for f in ("halt", "flatten") if store.get(f)]
    print(f"mode {cfg.mode}" + (f"  [{', '.join(flags)}]" if flags else ""))
    for paper in (False, True):
        pos = store.open_positions(paper)
        floating = sum(p.last_value - p.remaining_cost for p in pos)
        print(f"\n{'PAPER' if paper else 'LIVE'}  today {fmt(store.realized(paper, day_start()))} SOL"
              f"   all time {fmt(store.realized(paper))} SOL   open {fmt(floating)} SOL")
        for p in pos:
            print(f"  {p.strategy:<7}{(p.note or p.mint)[:22]:<24}{fmt(p.pnl)} SOL"
                  f"  {(time.time() - p.opened) / 60:.0f} min  {p.mint}")
    learner = Learner(cfg.learning, store)
    for column in ("strategy", "source"):
        rows = [r[0] for r in store.db.execute(
            f"SELECT DISTINCT {column} FROM positions WHERE status='closed'")]
        if rows:
            print(f"\nby {column}: trades, wins, average return")
        for r in rows:
            s = learner.stats(column, r)
            print(f"  {r[:52]:<54}{s.n:>4}{s.wins / s.n if s.n else 0:>7.0%}{s.mean:>+9.1%}"
                  + ("  muted" if learner.losing(s) else ""))
    skips = store.db.execute(
        "SELECT result, COUNT(*) c FROM decisions WHERE ts>? AND result LIKE 'skip:%' "
        "GROUP BY result ORDER BY c DESC LIMIT 8", (time.time() - 86400,)).fetchall()
    if skips:
        print("\nwhy ideas were skipped (24h)")
        for r in skips:
            print(f"  {r['c']:>4}  {r['result'][6:100]}")


async def vet(cfg, secrets, address: str) -> int:
    from .chain import judge
    from .services import Jupiter, Rpc
    async with Http() as http:
        print(f"reading the last {cfg.copy.vet_transactions} transactions, please wait...")
        jup = Jupiter(http, secrets.jupiter_key)
        g = await judge(Rpc(http, secrets.rpc_url), jup, address, cfg.copy.vet_transactions, await jup.sol_usd())
    print(f"trades {g.trades}, finished tokens {g.tokens_closed}, win rate {g.win_rate:.0%}\n"
          f"realized {g.realized_sol:+.2f} SOL, unsold coins {g.unsold_gain_sol:+.2f} / {-g.stuck_sol:+.2f} SOL\n"
          f"best token is {g.best_token_share:.0%} of profit, median hold {g.median_hold_min:.0f} min, "
          f"{g.trades_per_day:.0f} trades/day\n"
          f"copying them 15 seconds late: {g.copied} trades, average {g.copy_gain:+.0%} after costs")
    print("OK TO FOLLOW (past results do not repeat reliably)" if g.ok else
          "DO NOT FOLLOW\n - " + "\n - ".join(g.reasons))
    return 0 if g.ok else 1


async def discover(cfg, secrets, minutes: float) -> int:
    from .discover import find
    from .services import DexScreener, Jupiter, Rpc
    async with Http() as http:
        found = await find(Rpc(http, secrets.rpc_url), Jupiter(http, secrets.jupiter_key),
                           DexScreener(http), cfg.copy.vet_transactions, minutes * 60,
                           extra=[*cfg.scalp.watch, *cfg.news.keywords.values()])
    if not found:
        print("nobody passed this time; that is common. Try again later.")
        return 1
    print("\n# Paste into config.toml. A good record is not a promise.")
    for i, (wallet, g) in enumerate(found, 1):
        print(f"\n# {g.tokens_closed} tokens, {g.win_rate:.0%} wins, {g.realized_sol:+.1f} SOL, "
              f"holds {g.median_hold_min:.0f} min\n[[copy.leaders]]\n"
              f'name = "trader{i}"\naddress = "{wallet}"')
    return 0


async def research(cfg, secrets, mint: str) -> int:
    from .engine import Engine
    from .safety import Unsafe
    async with Http() as http:
        e = Engine(cfg, secrets, Store(":memory:"), http)
        s = (await e.dex.snapshots([mint])).get(mint)
        if s:
            print(f"{s.symbol} on {s.dex}: liquidity ${s.liquidity_usd or 0:,.0f}, market cap "
                  f"${s.market_cap_usd:,.0f}, age {s.age_min / 60:.1f} h\nlast 5 min: ${s.volume_m5:,.0f} "
                  f"volume, {s.buys_m5} buys / {s.sells_m5} sells, {s.change_m5:+.1f}%")
        try:
            await e.safety.check(mint, int(cfg.risk.trade_sol * LAMPORTS))
        except Unsafe as x:
            print(f"FAILS safety checks: {x}")
            return 1
    print("passes the safety checks (that means tradable, not good)")
    return 0


async def doctor(cfg, secrets) -> int:
    """Call every service once and confirm the answers look the way the bot expects."""
    from .feeds import SnipeFeed, SocialFeed, parse_feed
    from .services import USDC, DexScreener, Jupiter, Rpc, RugCheck
    bonk = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
    failed = 0
    async with Http() as http:
        async def jup():
            return f"SOL is ${await Jupiter(http, secrets.jupiter_key).sol_usd():.2f}"

        async def rpc():
            info = await Rpc(http, secrets.rpc_url).mint_info(USDC)
            assert info and info.get("mintAuthority"), "unexpected mint data"
            return "ok"

        async def dex():
            d = DexScreener(http)
            s = (await d.snapshots([bonk]))[bonk]
            assert s.liquidity_usd and s.buys_m5 + s.sells_m5 >= 0, "unexpected pair data"
            return f"{s.symbol} liquidity ${s.liquidity_usd:,.0f}, {len(await d.trending())} trending"

        async def rug():
            r = await RugCheck(http).report(bonk)
            missing = {"score_normalised", "topHolders", "rugged"} - r.keys()
            assert not missing, f"report lacks {missing}"
            return f"risk score {r['score_normalised']}"

        async def pump():
            async with http.websocket(SnipeFeed.URL) as ws:
                await ws.send_json({"method": "subscribeNewToken"})
                async with asyncio.timeout(60):
                    async for m in ws:
                        d = m.json()
                        if d.get("mint"):
                            missing = {"txType", "solAmount"} - d.keys()
                            assert not missing, f"launch lacks {missing}"
                            return "receiving launches"
            raise AssertionError("closed without a launch")

        async def news():
            return f"{sum([len(parse_feed(await http.fetch(u))) for u in cfg.news.feeds])} headlines"

        async def x():
            r = await http.json(SocialFeed.URL, params={"query": "from:solana", "max_results": "10"},
                                headers={"Authorization": f"Bearer {secrets.x_bearer}"})
            return f"{len(r.get('data') or [])} posts"

        checks = {"Jupiter": jup, "Solana RPC": rpc, "DexScreener": dex, "RugCheck": rug, "PumpPortal": pump}
        if cfg.news.feeds:
            checks["News feeds"] = news
        if secrets.x_bearer:
            checks["X"] = x
        for name, fn in checks.items():
            try:
                print(f"OK    {name}: {await fn()}")
            except Exception as e:
                failed += 1
                print(f"FAIL  {name}: {type(e).__name__}: {e}")
    return 1 if failed else 0


async def radar(cfg, store) -> int:
    from .radar import Radar, report
    from .services import DexScreener, RugCheck
    async with Http() as http:
        r = Radar(cfg.radar, cfg.safety, store, http, DexScreener(http), RugCheck(http))
        print("scanning, this takes a minute or two...\n")
        print(report(await r.scan(), r.rows(), r.lessons()))
    return 0


async def backtest(cfg, store) -> int:
    from .backtest import Backtest, report
    async with Http() as http:
        def progress(n, total):
            print(f"\rreading price history {n}/{total}", end="", flush=True)
        r = await Backtest(cfg, store, http).run(progress)
    print("\n\n" + report(r))
    return 0


async def run(cfg, secrets, store) -> None:
    from .engine import Engine
    async with Http() as http:
        await Engine(cfg, secrets, store, http).run()


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="memebot")
    ap.add_argument("--config", default="config.toml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, text in [("run", "start the bot"), ("status", "profit, positions and what it has learned"),
                       ("doctor", "test every connection"), ("radar", "scan the news stories for coins"),
                       ("backtest", "replay the bot's past ideas against real prices"), ("stop", "open no new trades"),
                       ("resume", "allow trades again and reset the total loss limit"),
                       ("sell-all", "stop, and sell everything (the bot must be running)")]:
        sub.add_parser(name, help=text)
    sub.add_parser("vet", help="grade a trader's wallet").add_argument("address")
    sub.add_parser("discover", help="search trending coins for traders worth following").add_argument(
        "--minutes", type=float, default=15)
    sub.add_parser("research", help="check one token").add_argument("mint")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname).1s %(message)s",
                        datefmt="%H:%M:%S")
    try:
        cfg, secrets = load_config(a.config), load_secrets()
        if a.cmd == "vet":
            sys.exit(asyncio.run(vet(cfg, secrets, a.address)))
        if a.cmd == "discover":
            sys.exit(asyncio.run(discover(cfg, secrets, a.minutes)))
        if a.cmd == "doctor":
            sys.exit(asyncio.run(doctor(cfg, secrets)))
        if a.cmd == "research":
            cfg.mode = "paper"  # never needs the wallet
            sys.exit(asyncio.run(research(cfg, secrets, a.mint)))
        store = Store(cfg.database)
        if a.cmd == "status":
            status(cfg, store)
        elif a.cmd == "radar":
            sys.exit(asyncio.run(radar(cfg, store)))
        elif a.cmd == "backtest":
            sys.exit(asyncio.run(backtest(cfg, store)))
        elif a.cmd == "stop":
            store.set("halt", True)
            print("no new trades; open ones are still managed")
        elif a.cmd == "sell-all":
            store.set("halt", True)
            store.set("flatten", True)
            print("the running bot will sell everything within seconds")
        elif a.cmd == "resume":
            store.set("loss_base_live", store.realized(False))
            store.set("halt", False)
            store.set("flatten", False)
            print("trading allowed again")
        else:
            # Two copies on one wallet would trade against each other.
            lock = open(Path(cfg.database).with_suffix(".db-lock"), "w")
            try:
                if fcntl:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise ConfigError("the bot is already running") from None
            asyncio.run(run(cfg, secrets, store))
    except (ConfigError, HttpError) as e:
        sys.exit(f"error: {e}")
    except KeyboardInterrupt:
        print("\nstopped. Open positions are NOT watched while the bot is off.")
