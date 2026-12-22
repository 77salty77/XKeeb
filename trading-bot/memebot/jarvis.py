"""Jarvis: a private control screen for the bot, with voice. Runs only on this computer.

It answers questions and can pause, resume, follow and sell. On purpose it cannot switch on
real money, raise a limit or see a key: those need a person editing the files.
"""
from __future__ import annotations

import asyncio
import collections
import hmac
import logging
import re
import secrets
import time
import webbrowser
from pathlib import Path

from aiohttp import web

from .backtest import Backtest, Score, verdict
from .chain import judge
from .config import LAMPORTS
from .feeds import addresses
from .learner import LUCKY, proof
from .net import HttpError
from .safety import Unsafe
from .services import MONEY, STABLES, WSOL, NoRoute
from .store import day_start

log = logging.getLogger("memebot.jarvis")
TRADE = re.compile(r"(PAPER|LIVE) (BUY|SELL(?: \d+%)?)(?: of)? (.+?) for ([\d.]+) SOL(?:: (.+))?$")
KEY = re.compile(r"[1-9A-HJ-NP-Za-km-z]{80,}")  # how wallet apps show a private key
REASONS = {"take-profit": "taking profit", "stop-loss": "stop loss", "trailing-stop": "trailing stop",
           "breakeven-stop": "protecting the gain", "time-limit": "time is up", "leader-sold": "the trader sold",
           "manual": "you told me to", "bad-news": "bad news", "bad-post": "a warning post"}


def sayable(name: str) -> str:
    """Coin names are written by strangers; keep only what can be read out."""
    return re.sub(r"[^\w ]", "", name).strip()[:24] or "a coin"


def spoken(line: str) -> str | None:
    m = TRADE.search(line)
    if not m:
        return line.removeprefix("ALERT: ") if line.startswith("ALERT: ") else None
    kind, side, name, amount, reason = m.groups()
    money = "practice " if kind == "PAPER" else "real "
    verb = "Bought" if side == "BUY" else "Sold half of" if "50" in side else "Sold"
    tail = f", {REASONS.get(reason, reason)}" if reason and side != "BUY" else ""
    return f"{verb} {sayable(name)} for {float(amount):.3f} {money}SOL{tail}."


class Events(logging.Handler):
    """Keeps the latest log lines for the screen."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.lines: collections.deque = collections.deque(maxlen=200)
        self.count = 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = record.getMessage()[:300]
        except Exception:
            return
        self.count += 1
        self.lines.append({"id": self.count, "ts": record.created, "level": record.levelname,
                           "text": text, "say": spoken(text)})


class Jarvis:
    def __init__(self, engine):
        self.e, self.cfg, self.store = engine, engine.cfg.jarvis, engine.store
        self.token = secrets.token_urlsafe(24)
        self.started = time.time()
        self.testing = False
        self.events = Events()
        self.pending: tuple[str, float] | None = None
        self.jobs: set[asyncio.Task] = set()
        self.sol_usd = 0.0
        self.fomo: dict = {}
        self.live_cash = 0
        self.base: dict[str, float] = {}
        self.junk: dict[str, float] = {}  # worthless coins, looked at again after an hour

    # -- your fomo wallet, look but never touch --
    def fomo_address(self) -> str:
        said = self.store.get("fomo_wallet")
        return self.cfg.fomo_wallet if said is None else said

    def set_fomo(self, address: str) -> None:
        self.store.set("fomo_wallet", address)
        self.fomo = {}  # never show one wallet's money under another's address
        self.base.clear()

    async def refresh_fomo(self) -> None:
        address = self.fomo_address()
        if not address:
            self.fomo = {}
            return
        lamports, held = await self.e.rpc.balance(address), await self.e.rpc.holdings(address)
        # Known wallets collect thousands of spam coins, so do not price them all every time.
        now = time.time()
        look = [m for m in held if m not in MONEY and now - self.junk.get(m, 0) > 3600]
        snaps = await self.e.dex.snapshots(look)
        self.junk |= {m: now for m in look if m not in snaps}
        coins = []
        for mint, s in snaps.items():
            liquidity = s.liquidity_usd or 0
            # Spam coins claim absurd prices. Nobody can take out more than the pool holds.
            value = min(held.get(mint, 0) * s.price_usd, liquidity / 2)
            if value < 1 or liquidity < 5000:
                self.junk[mint] = now
                continue
            coins.append({"symbol": s.symbol, "mint": mint, "value": value, "h1": s.change_h1})
        if address != self.fomo_address():
            return  # you picked another wallet while this one was being read
        for c in coins:
            self.watch_price(c["symbol"], c["mint"], snaps[c["mint"]].price_usd)
        cash = sum(held.get(m, 0) for m in STABLES)
        sol_value = (lamports / LAMPORTS + held.get(WSOL, 0)) * self.sol_usd
        coins.sort(key=lambda c: -c["value"])
        self.fomo = {"address": address, "sol": sol_value, "cash": cash, "coins": coins[:12],
                     "total": sol_value + cash + sum(c["value"] for c in coins), "ts": time.time()}

    def watch_price(self, symbol: str, mint: str, price: float) -> None:
        base = self.base.setdefault(mint, price)
        if not base or 0.75 * base < price < 1.5 * base:
            return
        log.warning("ALERT: %s in your fomo wallet is %s %.0f percent.", sayable(symbol),
                    "down" if price < base else "up", abs(100 * (price / base - 1)))
        self.base[mint] = price

    async def watch(self) -> None:
        while True:
            try:
                self.sol_usd = await self.e.jup.sol_usd()
                if self.e.live:
                    self.live_cash = await self.e.live.cash()
                await self.refresh_fomo()
            except (HttpError, NoRoute) as e:
                log.debug("watch: %s", e)
            await asyncio.sleep(90)

    # -- what the screen shows --
    def book(self, paper: bool) -> dict:
        done = [p for p in self.store._positions("status='closed' AND reason!='external' AND paper=?",
                                                 (int(paper),))]
        p = proof([x.pnl for x in done])
        open_pos = self.store.open_positions(paper)
        cash = self.store.paper_cash(round(self.e.cfg.risk.paper_bankroll_sol * LAMPORTS)) if paper else self.live_cash
        return {"account": self.e.risk.equity(paper, cash) / LAMPORTS,
                "refills": self.store.get("paper_refills", 0) if paper else 0,
                "today": self.store.realized(paper, day_start()) / LAMPORTS,
                "all": self.store.realized(paper) / LAMPORTS,
                "open": sum(x.last_value - x.remaining_cost for x in open_pos) / LAMPORTS,
                "trades": p.n, "wins": p.wins, "closed": p.total / LAMPORTS,
                "without_best": p.without_best / LAMPORTS}

    def curve(self, paper: bool) -> list:
        total, out = 0, []
        for ts, pnl in self.store.db.execute(
                "SELECT ts,pnl FROM fills WHERE paper=? ORDER BY ts", (int(paper),)):
            total += pnl
            out.append([ts, total / LAMPORTS])
        step = max(1, len(out) // 400)
        return out[::step] + (out[-1:] if len(out) % step != 1 and step > 1 else [])

    def followed(self) -> list[dict]:
        merged = {x.address: x.name for x in self.e.cfg.copy.leaders}
        merged |= {a: n for a, n in self.store.get("leaders", {}).items() if a not in merged}
        out = []
        for address, name in merged.items():
            vet = self.store.get(f"vet:{address}")
            state = "checking" if not vet else "following" if vet["ok"] else "rejected"
            out.append({"name": name, "address": address, "state": state,
                        "why": "; ".join(vet["reasons"]) if vet else ""})
        return out

    def state(self, after: int) -> dict:
        rows = lambda ps: [{"name": p.note or p.mint[:8], "mint": p.mint, "strategy": p.strategy,
                            "paper": bool(p.paper), "pnl": p.pnl / LAMPORTS, "cost": p.cost / LAMPORTS,
                            "opened": p.opened, "closed": p.closed, "reason": p.reason} for p in ps]
        return {"mode": self.e.cfg.mode, "halted": bool(self.store.get("halt")),
                "selling": bool(self.store.get("flatten")), "now": time.time(), "started": self.started,
                "sol_usd": self.sol_usd, "call_me": self.cfg.call_me,
                "paper": self.book(True), "live": self.book(False),
                "curve": self.curve(not self.e.cfg.live or not self.curve(False)),
                "positions": rows(self.store.open_positions()),
                "trades": rows(self.store._positions("status='closed' ORDER BY closed DESC LIMIT 30")),
                "need": self.e.cfg.learning.live_min_trades, "lucky": LUCKY,
                "leaders": self.followed(),
                "fomo": self.fomo or {"address": self.fomo_address(), "reading": True}, "radar": self.radar_state(),
                "backtest": self.backtest_state(), "last": self.events.count,
                "events": [x for x in self.events.lines if x["id"] > after]}

    def radar_state(self) -> dict:
        r = self.store.get("radar")
        if not r:
            return {}
        keep = ("symbol", "mint", "story", "average", "against", "market_cap", "good")
        picks = [{k: p[k] for k in ("symbol", "ts", "price", "last", "state")} for p in self.e.radar.rows("shown=1")[:8]]
        return {"ts": r["ts"], "coins": [{k: c[k] for k in keep} for c in r["top"] or r["near"]],
                "good": bool(r["top"]), "watch": r["watch"], "stories": len(r["stories"]), "picks": picks,
                "hits": self.e.radar.lessons()["hits"]}

    def backtest_state(self) -> dict:
        r = self.store.get("backtest")
        if not r:
            return {}
        return {"ts": r["ts"], "size": r["size"], "rows": [
            {"strategy": k, **v["now"], "verdict": verdict(Score(**v["now"]))} for k, v in r["strategies"].items()]}

    # -- commands --
    def job(self, coro) -> None:
        task = asyncio.create_task(coro)
        self.jobs.add(task)
        task.add_done_callback(self.jobs.discard)

    async def vet(self, address: str) -> None:
        try:
            g = await judge(self.e.rpc, self.e.jup, address, self.e.cfg.copy.vet_transactions,
                            await self.e.jup.sol_usd())
        except (HttpError, NoRoute) as e:
            log.warning("ALERT: I could not finish checking that trader. %s", e)
            return
        who = f"Trader {address[:4]}"
        if g.ok:
            log.info("ALERT: %s passed. %.0f SOL made on %d coins, %.0f percent wins. Say follow, then "
                     "the address, to copy them.", who, g.realized_sol, g.tokens_closed, 100 * g.win_rate)
        else:
            log.info("ALERT: %s did not pass: %s.", who, "; ".join(g.reasons))

    async def check(self, mint: str) -> str:
        try:
            snap, _ = await self.e.safety.check(mint, int(self.e.cfg.risk.trade_sol * LAMPORTS))
        except Unsafe as e:
            if str(e) == "not a token address":
                return ("That is not a coin. If it is your own wallet, say: watch my wallet, then the address. "
                        "If it is a trader, say: follow, then the address.")
            return f"I would not touch it: {e}."
        return (f"{sayable(snap.symbol)} passes my safety checks. Liquidity {snap.liquidity_usd or 0:,.0f} dollars, "
                f"{snap.change_h1:+.0f} percent this hour. That means tradable, not good.")

    def report(self) -> str:
        live = self.e.cfg.live and self.book(False)["trades"]
        b, kind = self.book(not live), "real" if live else "practice"
        if not b["trades"]:
            return "No finished trades yet, so there is nothing to judge."
        text = (f"{b['closed']:+.3f} {kind} SOL over {b['trades']} finished trades, {b['wins']} of them wins. ")
        if b["trades"] <= LUCKY:
            return text + "That is far too few to mean anything."
        text += f"Without the {LUCKY} luckiest it is {b['without_best']:+.3f}. "
        need = self.e.cfg.learning.live_min_trades
        if b["closed"] <= 0:
            return text + "So no, it is losing."
        if b["without_best"] <= 0:
            return text + "So no, it is not really profitable yet. Luck is carrying it."
        if b["trades"] < need:
            return text + f"Promising, but I want {need} trades before anyone trusts it."
        return text + "That is a real edge so far. It can still disappear."

    async def answer(self, text: str) -> str:
        t = text.lower().strip()
        found = addresses(text)
        has = lambda *words: any(re.search(rf"\b{w}\b", t) for w in words)
        pending, self.pending = self.pending, None
        if pending and time.time() < pending[1] and has("yes", "confirm", "do it"):
            self.store.set("halt", True)
            self.store.set("flatten", True)
            log.warning("selling everything, on your order")
            return "Selling everything now, and I will not buy again until you say resume."
        if KEY.search(text):
            return ("Careful, that looks like a private key. I did not save it. If it is one, move your money to a new "
                    "wallet now, and never paste it again. I only ever need your public address, which is shorter.")
        if has("private key", "seed phrase", "secret key"):
            return "Never type a key here, or anywhere someone asks for it. It only belongs in the dot env file."
        if has("real money", "go live", "live mode"):
            return ("I cannot switch on real money. You do that by hand, in the files, and that is deliberate. "
                    + self.report())
        m = re.match(r"(?:please )?watch for (.{2,40}?)(?: because (.+))?$", text.strip(" ."), re.I)
        if m and not found:
            self.e.radar.add(m.group(1).strip(), (m.group(2) or "").strip())
            return f"{sayable(m.group(1))} is on the watchlist. I look for a coin with that name on every scan."
        m = re.match(r"stop watching for (.{2,40})$", text.strip(" ."), re.I)
        if m:
            return "Removed it." if self.e.radar.drop(m.group(1)) else "That is not one you added. Edit stories dot toml instead."
        if has("sell", "dump", "liquidate") and has("all", "everything", "sell-all"):
            n = len(self.store.open_positions())
            if not n:
                return "There is nothing to sell."
            self.pending = ("sell-all", time.time() + 30)
            return f"That sells {n} open position{'s' * (n != 1)}. Say yes to confirm."
        if has("why", "skip", "skipped"):
            rows = self.store.db.execute(
                "SELECT result, COUNT(*) FROM decisions WHERE ts>? AND result LIKE 'skip:%' "
                "GROUP BY result ORDER BY 2 DESC LIMIT 3", (time.time() - 86400,)).fetchall()
            return "Most common reasons I said no today: " + "; ".join(
                f"{r[0][6:90]}, {r[1]} times" for r in rows) + "." if rows else "I have not turned anything down today."
        if has("unfollow") or re.search(r"\bstop (following|copying)\b", t):
            saved = self.store.get("leaders", {})
            gone = [a for a in saved if a in found or saved[a].lower() in t.split()]
            self.store.set("leaders", {a: n for a, n in saved.items() if a not in gone})
            return f"Stopped following {len(gone)} trader{'s' * (len(gone) != 1)}." if gone else \
                "I do not follow them, or they are set in config dot toml. Remove them there."
        if has("stop") and has("watching", "watch") and has("wallet", "fomo") or \
                has("forget", "remove", "unwatch") and has("my") and has("wallet", "fomo"):
            self.set_fomo("")
            return "Done. I no longer watch your fomo wallet."
        if has("stop", "pause", "halt"):
            self.store.set("halt", True)
            return "Paused. No new trades, but I am still watching the open ones."
        if has("resume", "unpause", "start trading", "back to work"):
            self.store.set("loss_base_live", self.store.realized(False))
            self.store.set("halt", False)
            self.store.set("flatten", False)
            return "Back to work."
        if found and has("my", "watch") and has("wallet", "fomo"):
            self.set_fomo(found[0])
            self.job(self.refresh_quietly())
            return "I will watch that wallet and warn you about big moves. I can only look, not trade it."
        if found and has("follow", "copy"):
            m = re.search(r"\bas (\w{1,20})", text)
            saved = self.store.get("leaders", {})
            saved[found[0]] = m.group(1) if m else f"trader {found[0][:4]}"
            self.store.set("leaders", saved)
            return "I am checking their record first. If they pass, I copy them. This can take several minutes."
        if found and has("trader", "vet", "wallet", "who"):
            self.job(self.vet(found[0]))
            return "Reading their trades. I will tell you when I am done, it can take several minutes."
        if found:
            return await self.check(found[0])
        if re.search(r"\b0x[0-9a-f]{40}\b", t):
            return "That address is not a Solana one. In the fomo app, copy the Solana address. It does not start with 0x."
        if has("fomo", "wallet", "bag", "bags"):
            f = self.fomo
            if re.search(r"\b\w{25,}", t):
                return "That is not a complete Solana address. Copy the whole address from the fomo app and paste it again."
            if not f and self.fomo_address():
                return "I am still reading your fomo wallet. Ask me again in a minute."
            if not f:
                return "Say: watch my wallet, then your public Solana address from the fomo app."
            top = ", ".join(f"{sayable(c['symbol'])} {c['value']:,.0f}" for c in f["coins"][:3])
            return f"Your fomo wallet holds about {f['total']:,.0f} dollars" + (f". Biggest: {top}." if top else ".")
        if has("follow", "following", "traders", "leaders", "copying"):
            f = self.followed()
            return "; ".join(f"{sayable(x['name'])}: {x['state']}" for x in f) + "." if f else \
                "Nobody yet. Say follow, then a Solana wallet address."
        if has("size", "sizing", "sizes", "big", "account", "balance", "bet"):
            b, r = self.book(not self.e.cfg.live), self.e.cfg.risk
            text = f"The {'real' if self.e.cfg.live else 'practice'} account is worth {b['account']:.3f} SOL"
            text += f", about {b['account'] * self.sol_usd:,.0f} dollars" if self.sol_usd else ""
            if b["refills"]:
                text += f", after running dry {b['refills']} time{'s' * (b['refills'] != 1)}"
            return text + (f". I pick each size myself: around {r.trade_pct:.0f} percent, more for what works and less "
                           f"for what does not, never above {r.max_trade_pct:.0f} percent or {r.max_trade_sol} SOL, and "
                           f"never so small that fees eat it." if r.auto_size else f". Trades are a fixed {r.trade_sol} SOL.")
        if has("radar", "scan", "scanning") or has("news") and has("coin", "coins", "check", "new"):
            if has("scan", "scanning", "check", "now", "run"):
                self.job(self.scan())
                return "Scanning the stories now. It takes a minute or two."
            return self.radar_line()
        if has("backtest", "backtests", "back test", "backtesting", "replay"):
            if not self.store.get("backtest") or has("run", "start", "now", "again", "new"):
                self.job(self.backtest())
                return "Replaying my past ideas against real prices. The price service is slow, so give it several minutes."
            return self.backtest_line()
        if has("scoreboard", "hit rate", "picks", "watchlist"):
            return self.radar_line()
        if has("position", "positions", "holding", "open", "own"):
            ps = self.store.open_positions()
            return "; ".join(f"{sayable(p.note or 'a coin')} {p.pnl / LAMPORTS:+.3f} SOL" for p in ps) + "." if ps \
                else "No open positions."
        if has("learn", "learned", "learning", "strategy", "strategies", "best", "working"):
            rows = [(s, self.e.learner.stats("strategy", s)) for s in ("copy", "snipe", "scalp", "social", "news")]
            rows = [(s, x) for s, x in rows if x.n]
            return "; ".join(f"{s}: {x.wins} of {x.n} won, average {x.mean:+.0%}" for s, x in rows) + "." if rows \
                else "Nothing yet. I learn from finished trades."
        if has("profit", "profitable", "profits", "status", "doing", "money", "up", "down", "ready", "report", "looking"):
            return self.report()
        if has("hello", "hi", "hey", "jarvis", "thanks"):
            return f"At your service, {self.cfg.call_me}."
        return ("I can: report, show positions, explain skips, pause, resume, sell everything, check a coin address, "
                "vet or follow a trader's wallet, watch your fomo wallet, scan the news, watch for a coin name, and run a backtest.")

    async def scan(self) -> None:
        try:
            await self.e.radar.scan()
        except HttpError as e:
            log.warning("ALERT: The news scan failed. %s", e)
            return
        log.info("ALERT: %s", self.radar_line())

    async def backtest(self) -> None:
        if self.testing:
            return
        self.testing = True
        try:
            await Backtest(self.e.cfg, self.store, self.e.http).run()
        except HttpError as e:
            log.warning("ALERT: The backtest failed. %s", e)
            return
        finally:
            self.testing = False
        log.info("ALERT: %s", self.backtest_line())

    def backtest_line(self) -> str:
        rows = self.backtest_state()["rows"]
        return "Backtest: " + "; ".join(
            f"{r['strategy']}, {r['n']} trades, {r['mean']:+.0%} each: {r['verdict']}" for r in rows) + "." if rows \
            else "Nothing to replay yet. I need a few hours of practice first."

    def radar_line(self) -> str:
        r, l = self.store.get("radar"), self.e.radar.lessons()
        if not r:
            return "No scan yet. Say scan the news."
        text = "; ".join(f"{sayable(c['symbol'])} scores {c['average']:.1f} for {c['story']}" for c in r["top"])
        text = f"{text}. None of these is a sure thing." if text else "Nothing good right now."
        tally = f" Scoreboard: {l['hits']} of {l['picks']} picks doubled." if l["picks"] else " No finished picks yet."
        return f"{text} I checked {r['checked']} coins for {len(r['stories'])} stories.{tally}"

    async def refresh_quietly(self) -> None:
        try:
            await self.refresh_fomo()
        except HttpError as e:
            log.warning("could not read your fomo wallet: %s", e)

    # -- web --
    @web.middleware
    async def guard(self, request: web.Request, handler):
        # Stops other websites from reaching this server through the browser.
        if request.headers.get("Host") not in (f"127.0.0.1:{self.cfg.port}", f"localhost:{self.cfg.port}"):
            raise web.HTTPForbidden()
        if request.path != "/" and not hmac.compare_digest(
                request.headers.get("X-Jarvis", "").encode(), self.token.encode()):
            raise web.HTTPForbidden()
        return await handler(request)

    async def page(self, request: web.Request) -> web.Response:
        nonce = secrets.token_urlsafe(16)
        html = (Path(__file__).parent / "jarvis.html").read_text("utf-8")
        return web.Response(
            text=html.replace("__NONCE__", nonce).replace("__TOKEN__", self.token), content_type="text/html",
            headers={"Content-Security-Policy": f"default-src 'none'; script-src 'nonce-{nonce}'; style-src "
                     f"'nonce-{nonce}'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
                     "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    async def get_state(self, request: web.Request) -> web.Response:
        after = request.query.get("after", "0")
        return web.json_response(self.state(int(after) if after.isdigit() else 0))

    async def command(self, request: web.Request) -> web.Response:
        try:
            text = str((await request.json()).get("text", ""))[:300]
        except (ValueError, AttributeError):
            raise web.HTTPBadRequest() from None
        try:
            reply = await self.answer(text)
        except (HttpError, NoRoute) as e:
            reply = f"I could not reach a service I need: {e}"
        return web.json_response({"reply": reply, "confirm": bool(self.pending)})

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self.guard], client_max_size=4096)
        app.add_routes([web.get("/", self.page), web.get("/api/state", self.get_state),
                        web.post("/api/command", self.command)])
        return app

    async def run(self) -> None:
        root = logging.getLogger("memebot")
        root.addHandler(self.events)
        runner = web.AppRunner(self.app(), access_log=None)
        try:
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", self.cfg.port).start()
            url = f"http://127.0.0.1:{self.cfg.port}"
            log.info("Jarvis is ready at %s", url)
            if self.cfg.open_browser:
                self.cfg.open_browser = False  # once, not after every restart
                await asyncio.to_thread(webbrowser.open, url)
            await self.watch()
        finally:
            root.removeHandler(self.events)
            await runner.cleanup()
