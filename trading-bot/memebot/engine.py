"""Ties it together: ideas in, checks, money limits, trade, watch, sell."""
from __future__ import annotations

import asyncio
import logging
import time

from . import backtest, exits
from .broker import Gone, LiveBroker, PaperBroker, TradeFailed, Unclear, load_keypair
from .config import LAMPORTS, Config, Secrets, check_live
from .feeds import CopyFeed, NewsFeed, ScalpFeed, SnipeFeed, SocialFeed
from .learner import Learner
from .models import ExitSignal, Position, Signal
from .net import Http, HttpError
from .radar import Radar
from .risk import Refused, RiskManager
from .safety import Safety, Unsafe
from .services import WSOL, DexScreener, Jupiter, NoRoute, Rpc, RugCheck
from .store import Store

log = logging.getLogger("memebot")
MAX_AGE = {"snipe": 60, "scalp": 45, "social": 120, "news": 300}
DEAD_AFTER_S = 600


def sol(lamports: float) -> str:
    return f"{lamports / LAMPORTS:.4f} SOL"


class SelfTest:
    def __init__(self, e: "Engine"):
        self.e = e

    async def run(self) -> None:
        await backtest.keep_testing(self.e.cfg, self.e.store, self.e.http)


class Engine:
    def __init__(self, cfg: Config, secrets: Secrets, store: Store, http: Http):
        self.cfg, self.store, self.http = cfg, store, http
        self.rpc = Rpc(http, secrets.rpc_url)
        self.jup = Jupiter(http, secrets.jupiter_key)
        self.dex = DexScreener(http)
        self.rug = RugCheck(http)
        self.safety = Safety(cfg.safety, self.rpc, self.jup, self.dex, self.rug)
        self.radar = Radar(cfg.radar, cfg.safety, store, http, self.dex, self.rug)
        self.risk = RiskManager(cfg.risk, store)
        self.learner = Learner(cfg.learning, store)
        self.paper = PaperBroker(cfg.risk, self.jup, store)
        self.live: LiveBroker | None = None
        if cfg.live:
            check_live(secrets)
        # Load the key in paper mode too if live positions are still open and need selling.
        if cfg.live or (secrets.private_key and any(
                not p.paper for p in store.open_positions() + store.pending())):
            self.live = LiveBroker(cfg.risk, self.jup, self.rpc, load_keypair(secrets.private_key))
        self.bearer = secrets.x_bearer
        self.queue: asyncio.Queue[Signal] = asyncio.Queue(200)
        self.rejected: dict[str, float] = {}
        self.no_route: dict[int, float] = {}
        self.busy: set[int] = set()
        self.reviewing: set[int] = set()
        self.recent: dict[tuple, float] = {}
        self.tasks: set[asyncio.Task] = set()

    def broker(self, paper: bool):
        if paper:
            return self.paper
        if not self.live:
            raise TradeFailed("a live position is open but SOLANA_PRIVATE_KEY is not set")
        return self.live

    # -- ideas --
    def emit(self, s: Signal | ExitSignal) -> None:
        if isinstance(s, ExitSignal):
            task = asyncio.create_task(self.forced_exit(s))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            return
        # Scanners see the same token again and again; one look per two minutes is enough.
        now, key = time.time(), (s.strategy, s.mint)
        if s.strategy != "copy" and now - self.recent.get(key, 0) < 120:
            return
        self.recent = {k: t for k, t in self.recent.items() if now - t < 120}
        self.recent[key] = now
        try:
            self.queue.put_nowait(s)
        except asyncio.QueueFull:
            log.warning("too many ideas at once, dropping %s", s.mint)

    async def forced_exit(self, s: ExitSignal) -> None:
        for p in self.store.open_positions():
            if p.mint == s.mint and s.source in (None, p.source):
                await self.sell(p, s.fraction, s.reason)

    # -- buying --
    async def consider(self, s: Signal) -> str:
        """Returns what happened, for the decision log."""
        try:
            result = await self._consider(s)
        except Unclear as e:
            result = f"UNCLEAR: {e}; will check again"
        except (Refused, Unsafe, TradeFailed, NoRoute, HttpError) as e:
            result = f"skip: {e}"
            if isinstance(e, Unsafe):
                self.rejected[s.mint] = time.time()
        self.store.decide(s.strategy, s.mint, s.source, result)
        log.info("%s %s (%s): %s", s.strategy, s.mint, s.note or s.source, result)
        return result

    async def _consider(self, s: Signal) -> str:
        now = time.time()
        limit = self.cfg.copy.max_delay_s if s.strategy == "copy" else MAX_AGE[s.strategy]
        if now - s.ts > limit:
            raise Refused(f"too late ({now - s.ts:.0f}s old)")
        if self.store.active_mint(s.mint):
            raise Refused("already in this token")
        if now - self.store.last_closed(s.mint) < self.cfg.risk.reentry_cooldown_min * 60:
            raise Refused("traded recently")
        if now - self.rejected.get(s.mint, 0) < 600:
            raise Refused("failed safety checks minutes ago")
        mult, real_money, why = self.learner.verdict(s.strategy, s.source)
        paper = not (self.cfg.live and real_money)
        broker = self.broker(paper)
        rules = self.cfg.strategy(s.strategy)
        factor = rules.size_factor * mult * s.confidence
        cash = await broker.cash()
        if paper and self.risk.too_small(True, cash) and not self.store.open_positions(True):
            self.refill()
            cash = await broker.cash()
        amount = self.risk.size(paper, cash, factor)
        snap, quote = await self.safety.check(s.mint, amount, new_launch=s.strategy == "snipe",
                                              max_loss=rules.exits.stop_loss_pct / 2)
        if s.leader_price:
            chase = 100 * (amount / quote.amount_out / s.leader_price - 1)
            if chase > self.cfg.copy.max_chase_pct:
                raise Refused(f"price already {chase:.0f}% above the leader's")
        self.risk.check_losses(paper, cash)
        # Last, so the record shows which ideas the safety checks would have let through.
        if self.cfg.learning.backtest_every_h and backtest.benched(self.store, s.strategy):
            raise Refused(f"{s.strategy} is benched: it loses in the backtest")
        # Saved before sending, so a crash mid-trade is found on restart.
        pid = self.store.create_pending(s.mint, s.strategy, s.source, paper, amount,
                                        s.note or snap.symbol)
        try:
            fill = await broker.buy(s.mint, amount, quote)
        except (TradeFailed, NoRoute, HttpError):
            self.store.drop_pending(pid)
            raise
        self.store.confirm(pid, fill.amount_in, fill.amount_out, fill.fees, fill.signature)
        tag = "PAPER" if paper else "LIVE"
        return f"{tag} BUY {snap.symbol} for {sol(amount)}" + (f" ({why})" if self.cfg.live and paper else "")

    def refill(self) -> None:
        """A used-up practice account starts over, but it is counted and said out loud."""
        n = self.store.get("paper_refills", 0) + 1
        self.store.set("paper_refills", n)
        log.warning("ALERT: The practice account is used up, %d time%s so far. With real money, that "
                    "would be gone. I am refilling it to keep learning.", n, "s" * (n != 1))

    async def buy_loop(self) -> None:
        while True:
            s = await self.queue.get()
            try:
                await self.consider(s)
            except Exception:
                log.exception("could not process idea for %s", s.mint)

    # -- selling --
    async def sell(self, p: Position, fraction: float, reason: str) -> None:
        if p.id in self.busy:
            return
        self.busy.add(p.id)
        try:
            fresh = [x for x in self.store.open_positions() if x.id == p.id]
            if not fresh:
                return
            p = fresh[0]
            qty = p.qty if fraction >= 0.99 else max(1, int(p.qty * fraction))
            fill = await self.broker(bool(p.paper)).sell(p.mint, qty, p.opened)
            # A live wallet can hold slightly less than recorded; a full exit is still full.
            sold = p.qty if qty == p.qty else fill.amount_in
            self.store.record_sell(p, sold, fill.amount_out, fill.fees, reason, fill.signature)
            log.info("%s SELL %.0f%% of %s for %s: %s", "PAPER" if p.paper else "LIVE",
                     100 * sold / p.qty, p.note or p.mint, sol(fill.amount_out), reason)
        except Gone:
            # A slow RPC node can miss a fresh buy, so only believe it later on.
            if time.time() - p.opened > 120:
                log.warning("%s is no longer in the wallet; no longer tracking it", p.mint)
                self.store.close_external(p.id)
        except (TradeFailed, Unclear, NoRoute, HttpError) as e:
            log.error("SELL FAILED %s (%s): %s. Will retry.", p.mint, reason, e)
        finally:
            self.busy.discard(p.id)

    async def review(self, p: Position) -> None:
        try:
            value = (await self.jup.order(p.mint, WSOL, p.qty)).amount_out
        except NoRoute:
            await self.unsellable(p)
            return
        except HttpError as e:
            log.warning("cannot price %s: %s", p.mint, e)
            return
        self.no_route.pop(p.id, None)
        multiple = value / p.remaining_cost
        fraction, reason = exits.decide(p, multiple, time.time(), self.cfg.strategy(p.strategy).exits)
        self.store.mark(p.id, value, multiple)
        if fraction:
            await self.sell(p, fraction, reason)

    async def unsellable(self, p: Position) -> None:
        since = self.no_route.setdefault(p.id, time.time())
        self.store.mark(p.id, 0, 0)
        if time.time() - since < DEAD_AFTER_S:
            return
        if not p.paper:
            log.error("LIVE position %s cannot be sold: no buyers. Will keep trying.", p.mint)
            return
        try:
            await self.jup.sol_usd(max_age=0)  # is it the token, or is Jupiter down?
        except (NoRoute, HttpError):
            return
        self.store.record_sell(p, p.qty, 0, 0, "rugged")
        log.warning("PAPER %s became unsellable: counted as a total loss", p.note or p.mint)

    async def look_after(self, p: Position, flatten: bool) -> None:
        try:
            await (self.sell(p, 1.0, "manual") if flatten else self.review(p))
        except Exception:
            log.exception("exit check failed for %s, retrying", p.mint)
        finally:
            self.reviewing.discard(p.id)

    async def exit_loop(self) -> None:
        while True:
            try:
                flatten = self.store.get("flatten")
                for p in self.store.open_positions():
                    # Each on its own task: one slow sale must not delay another's stop-loss.
                    if p.id not in self.reviewing:
                        self.reviewing.add(p.id)
                        task = asyncio.create_task(self.look_after(p, flatten))
                        self.tasks.add(task)
                        task.add_done_callback(self.tasks.discard)
                await self.recover()
                if flatten and not self.store.open_positions():
                    self.store.set("flatten", False)
                    log.info("everything is sold")
            except Exception:
                log.exception("exit check failed, retrying")
            await asyncio.sleep(self.cfg.exit_poll_s)

    # -- lifecycle --
    async def recover(self) -> None:
        """Settle buys whose outcome was lost to a crash or an outage."""
        for p in self.store.pending():
            if time.time() - p.opened < 180:
                continue  # may still be in progress
            held = 0 if p.paper else await self.broker(False).holding(p.mint)
            if held:
                fee = (self.cfg.risk.network_fee_sol + self.cfg.risk.token_account_rent_sol) * LAMPORTS
                self.store.confirm(p.id, p.cost, held, round(fee), "recovered")
                log.warning("recovered a live buy of %s whose outcome was unknown", p.mint)
            else:
                self.store.drop_pending(p.id)

    def feeds(self) -> dict:
        c = self.cfg
        all_ = {
            "copy": lambda: CopyFeed(c, self.store, self.rpc, self.jup, self.emit),
            "snipe": lambda: SnipeFeed(c, self.http, self.dex, self.emit),
            "scalp": lambda: ScalpFeed(c, self.dex, self.emit),
            "social": lambda: SocialFeed(c, self.store, self.http, self.bearer, self.emit),
            "news": lambda: NewsFeed(c, self.http, self.emit),
        }
        return {k: v() for k, v in all_.items() if c.strategy(k).enabled}

    async def keep_running(self, name: str, feed) -> None:
        delay = 5
        while True:
            started = time.time()
            try:
                await feed.run()
                return  # it had nothing to do
            except Exception as e:
                errs = e.exceptions if isinstance(e, ExceptionGroup) else [e]
                delay = 5 if time.time() - started > 300 else min(delay * 2, 300)
                log.warning("%s feed stopped (%s); restarting in %ds", name,
                            "; ".join(f"{type(x).__name__}: {x}" for x in errs), delay)
            await asyncio.sleep(delay)

    async def run(self) -> None:
        log.info("running in %s mode%s", self.cfg.mode.upper(),
                 f", wallet {self.live.address}" if self.live else "")
        async with asyncio.TaskGroup() as tg:
            tg.create_task(self.exit_loop())
            tg.create_task(self.buy_loop())
            if self.cfg.jarvis.enabled:
                from .jarvis import Jarvis
                tg.create_task(self.keep_running("jarvis", Jarvis(self)))
            if self.cfg.radar.enabled:
                tg.create_task(self.keep_running("radar", self.radar))
            if self.cfg.learning.backtest_every_h:
                tg.create_task(self.keep_running("backtest", SelfTest(self)))
            for name, feed in self.feeds().items():
                tg.create_task(self.keep_running(name, feed))
