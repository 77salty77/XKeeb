"""Everything runs offline against a fake market that speaks the services' JSON."""
import asyncio
import base64
import time
from pathlib import Path

import pytest
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import MessageV0, to_bytes_versioned
from solders.pubkey import Pubkey
from solders.signature import Signature
from solders.transaction import VersionedTransaction

from memebot import chain, exits
from memebot.broker import TradeFailed, load_keypair, sign
from memebot.chain import Swap, grade, parse_swap
from memebot.config import (LAMPORTS, LIVE_PHRASE, Config, ConfigError, Exits, Leader, Secrets,
                            _merge, load_config, load_secrets, validate)
from memebot.discover import find, human_pace, organic, promising, traders_of
from memebot.engine import Engine
from memebot.feeds import (CopyFeed, NewsFeed, SnipeFeed, SocialFeed, addresses, parse_feed,
                           scalp_ok, tone)
from memebot.jarvis import Jarvis, spoken
from memebot.models import ExitSignal, Position, Quote, Signal, Snapshot
from memebot.net import Http, HttpError, Limiter
from memebot.safety import Unsafe, check_mint, check_report, top10_pct
from memebot.services import USDC, WSOL, DexScreener
from memebot.store import Store

MINT = str(Pubkey.from_bytes(bytes([7] * 32)))
WALLET = str(Pubkey.from_bytes(bytes([9] * 32)))
KEY = Keypair()


def swap_tx(key, extra_signer=None):
    metas = [AccountMeta(key.pubkey(), True, True)]
    if extra_signer:
        metas.append(AccountMeta(extra_signer.pubkey(), True, False))
    payer = extra_signer.pubkey() if extra_signer else key.pubkey()
    msg = MessageV0.try_compile(payer, [Instruction(Pubkey.default(), b"x", metas)], [], Hash.default())
    n = msg.header.num_required_signatures
    return base64.b64encode(bytes(VersionedTransaction.populate(msg, [Signature.default()] * n))).decode()


class World:
    """price = lamports per raw token unit."""

    def __init__(self):
        self.price, self.spread, self.routes = 100.0, 0.005, True
        self.mint_info = {"mintAuthority": None, "freezeAuthority": None, "extensions": []}
        self.report = {"score_normalised": 5, "rugged": False, "topHolders": [{"address": "h", "pct": 5}]}
        self.tokens, self.sol = 0, 5 * LAMPORTS
        self.execute_mode, self.executed, self.rpc_down = "ok", 0, False
        self.pending = None
        self.txs, self.sigs, self.posts, self.queries = {}, [], [], []

    async def json(self, url, *, method="GET", params=None, body=None, headers=None, limiter=None, tries=3):
        if url.endswith("/order"):
            return self.order(params)
        if url.endswith("/execute"):
            return self.execute()
        if "dexscreener" in url:
            return [{"baseToken": {"address": m, "symbol": "TEST"}, "dexId": "raydium",
                     "liquidity": {"usd": 90000}, "marketCap": 50000, "pairCreatedAt": 1000,
                     "volume": {"m5": 40000}, "txns": {"m5": {"buys": 80, "sells": 20}},
                     "priceChange": {"m5": 5, "h1": 9}} for m in url.rsplit("/", 1)[1].split(",")]
        if "rugcheck" in url:
            return self.report
        if "api.x.com" in url:
            self.queries.append(params)
            return {"data": self.posts}
        if body["method"] == "getTransaction" and body["params"][0] == "odd":
            return {"error": {"message": "Transaction version (9) is not supported"}}
        return {"result": self.rpc(body["method"], body["params"])}

    def order(self, p):
        amount = int(p["amount"])
        if p["outputMint"] == USDC:
            return {"outAmount": str(amount * 200 // 1000)}  # SOL = $200
        if not self.routes:
            raise HttpError("jup", 400, "No routes found")
        buy = p["inputMint"] == WSOL
        out = int((amount / self.price if buy else amount * self.price) * (1 - self.spread))
        self.pending = (buy, amount, out)
        return {"outAmount": str(out), "requestId": "r",
                "transaction": swap_tx(KEY) if p.get("taker") else None}

    def execute(self):
        self.executed += 1
        if self.execute_mode in ("fail", "blackout"):
            if self.execute_mode == "blackout":
                self.rpc_down = True
                self.settle()
                raise HttpError("jup", 0, "timeout")
            return {"status": "Failed", "code": -1, "error": "slippage"}
        out = self.settle()
        if self.execute_mode == "lost_reply":
            raise HttpError("jup", 0, "timeout")
        return {"status": "Success", "signature": "sig", "outputAmountResult": str(out)}

    def settle(self):
        buy, amount, out = self.pending
        self.tokens += out if buy else -amount
        self.sol += -amount if buy else out
        return out

    def rpc(self, method, params):
        if self.rpc_down:
            raise HttpError("rpc", 503)
        if method == "getAccountInfo":
            return {"value": {"data": {"parsed": {"type": "mint", "info": self.mint_info}}}}
        if method == "getBalance":
            return {"value": self.sol}
        if method == "getTokenAccountsByOwner":
            return {"value": [{"account": {"data": {"parsed": {"info": {
                "tokenAmount": {"amount": str(self.tokens)}}}}}}] if self.tokens else []}
        if method == "getSignaturesForAddress":
            until, out = params[1].get("until"), []
            start = [s["signature"] for s in self.sigs].index(params[1]["before"]) + 1 if "before" in params[1] else 0
            for s in self.sigs[start:]:
                if s["signature"] == until:
                    break
                out.append(s)
            return out[:params[1]["limit"]]
        if method == "getTransaction":
            return self.txs[params[0]]
        raise AssertionError(method)


@pytest.fixture
def world():
    return World()


def engine(world, live=False, **learning):
    cfg = Config(mode="live" if live else "paper")
    cfg.jarvis.enabled = False
    for k, v in learning.items():
        setattr(cfg.learning, k, v)
    secrets = Secrets(private_key=str(KEY), live_confirm=LIVE_PHRASE) if live else Secrets()
    e = Engine(cfg, secrets, Store(":memory:"), world)
    if e.live:
        e.live.poll_s, e.live.settle_s = 0.001, 0.005
    return e


def tx(wallet, before, after, lamports, ts=None, payer=True, usdc=0):
    rows = lambda qty, usd: [{"owner": wallet, "mint": m, "uiTokenAmount": {"amount": str(q)}}
                             for m, q in ((MINT, qty), (USDC, usd)) if q]
    keys = [wallet, "x"] if payer else ["x", wallet]
    i = 0 if payer else 1
    pre, post = [10 ** 12] * 2, [10 ** 12] * 2
    post[i] += lamports - (5000 if payer else 0)
    return {"blockTime": ts or time.time(), "transaction": {"message": {"accountKeys": keys}},
            "meta": {"err": None, "fee": 5000, "preBalances": pre, "postBalances": post,
                     "preTokenBalances": rows(before, 10 ** 9), "postTokenBalances": rows(after, 10 ** 9 + usdc)}}


# ---------- full trades, paper ----------
async def test_paper_trade_take_profit_then_trailing_stop(world):
    e = engine(world)
    assert "PAPER BUY" in await e.consider(Signal("scalp", MINT, "momentum"))
    p, = e.store.open_positions()
    assert p.paper and world.executed == 0
    world.price *= 1.3
    await e.review(p)
    p, = e.store.open_positions()
    assert p.tp_done and 0.49 < p.qty / p.qty_initial < 0.51
    world.price *= 0.85
    await e.review(p)
    assert not e.store.open_positions()
    done, = e.store.closed("strategy", "scalp", 5)
    assert done.reason == "trailing-stop" and done.pnl > 0
    assert done.pnl == e.store.realized(True)  # both ledgers agree
    assert e.store.paper_cash(10 * LAMPORTS) == 10 * LAMPORTS + done.pnl


async def test_paper_flat_price_loses_money_to_costs(world):
    e = engine(world)
    await e.consider(Signal("copy", MINT, "w"))
    await e.sell(e.store.open_positions()[0], 1, "test")
    assert e.store.realized(True) < 0


async def test_stop_loss(world):
    e = engine(world)
    await e.consider(Signal("scalp", MINT, "m"))
    world.price *= 0.85
    await e.review(e.store.open_positions()[0])
    assert e.store.closed("strategy", "scalp", 1)[0].reason == "stop-loss"


async def test_rugged_paper_position_is_total_loss_but_an_outage_is_not(world, monkeypatch):
    e = engine(world)
    await e.consider(Signal("scalp", MINT, "m"))
    p, = e.store.open_positions()

    async def down(*a, **k):
        raise HttpError("jup", 503)
    with monkeypatch.context() as m:
        m.setattr(e.jup, "order", down)
        await e.review(p)
    assert not e.no_route and e.store.open_positions()
    world.routes = False
    await e.review(p)
    e.no_route[p.id] -= 700
    await e.review(p)
    done, = e.store.closed("strategy", "scalp", 1)
    assert done.reason == "rugged" and done.pnl == -done.cost - done.fees


# ---------- refusals ----------
@pytest.mark.parametrize("change,why", [
    (lambda w: w.mint_info.update(mintAuthority="x"), "print more"),
    (lambda w: w.mint_info.update(freezeAuthority="x"), "freeze"),
    (lambda w: w.mint_info.update(extensions=[{"extension": "permanentDelegate"}]), "permanentDelegate"),
    (lambda w: w.report.update(rugged=True), "rugged"),
    (lambda w: w.report.pop("score_normalised"), "no score"),
    (lambda w: w.report.update(topHolders=[{"address": "a", "pct": 70}]), "top 10"),
    (lambda w: setattr(w, "spread", 0.08), "loses"),
    (lambda w: setattr(w, "routes", False), "cannot buy and sell"),
    (lambda w: setattr(w, "rpc_down", True), "could not check"),
])
async def test_unsafe_tokens_are_refused(world, change, why):
    change(world)
    e = engine(world)
    result = await e.consider(Signal("copy", MINT, "w"))
    assert result.startswith("skip") and why in result
    assert not e.store.open_positions() and not e.store.pending()


async def test_refuses_duplicates_stale_and_chasing(world):
    e = engine(world)
    assert "too late" in await e.consider(Signal("copy", MINT, "w", ts=time.time() - 99))
    assert "above the leader" in await e.consider(Signal("copy", MINT, "w", leader_price=80))
    assert "BUY" in await e.consider(Signal("copy", MINT, "w", leader_price=99))
    assert "already in" in await e.consider(Signal("snipe", MINT, "p"))
    await e.sell(e.store.open_positions()[0], 1, "x")
    assert "traded recently" in await e.consider(Signal("snipe", MINT, "p"))


def closed_trade(store, pnl_sol, paper=True, strategy="scalp", source="m", cost_sol=0.1):
    pid = store.create_pending("mint", strategy, source, paper, 1)
    cost = int(cost_sol * LAMPORTS)
    store.confirm(pid, cost, 1000, 0, "")
    p = [x for x in store.open_positions() if x.id == pid][0]
    store.record_sell(p, 1000, cost + int(pnl_sol * LAMPORTS), 0, "x")


async def test_loss_limits_and_halt(world):
    e = engine(world)
    e.store.set("halt", True)
    assert "stopped by you" in await e.consider(Signal("scalp", MINT, "m"))
    e.store.set("halt", False)
    closed_trade(e.store, -0.31, cost_sol=0.4)
    assert "daily loss" in await e.consider(Signal("scalp", MINT, "m"))


def test_position_size_is_always_capped(world):
    e = engine(world)
    e.cfg.risk.auto_size = False
    assert e.risk.size(True, 10 * LAMPORTS, 100) == int(0.2 * LAMPORTS)
    with pytest.raises(Exception, match="free money"):
        e.risk.size(True, int(0.055 * LAMPORTS), 1)


# ---------- learning ----------
def test_learner_mutes_losers_and_gates_real_money(world):
    e = engine(world)
    assert e.learner.verdict("scalp", "m")[:2] == (1.0, False)
    for i in range(100):
        assert not e.learner.verdict("scalp", "m")[1]
        closed_trade(e.store, 0.02)
    mult, live, _ = e.learner.verdict("scalp", "m")
    assert live and 1 < mult <= 1.5
    for _ in range(40):
        closed_trade(e.store, -0.02)
    assert e.learner.verdict("scalp", "m")[:2] == (0.25, False)


def test_one_moonshot_does_not_rescue_a_losing_strategy(world):
    e = engine(world)
    e.cfg.learning.live_min_trades = 60
    for _ in range(3):
        closed_trade(e.store, 10)
    for i in range(100):  # recent results look fine, but only luck pays for the whole record
        closed_trade(e.store, -0.05 if i < 60 else 0.01)
    mult, live, why = e.learner.verdict("scalp", "m")
    assert not live and "luckiest" in why


# ---------- live ----------
async def test_live_mode_uses_paper_until_strategy_is_proven(world):
    e = engine(world, live=True)
    assert "PAPER BUY" in await e.consider(Signal("scalp", MINT, "m"))
    assert world.executed == 0


async def test_live_buy_and_sell(world):
    e = engine(world, live=True, live_min_trades=0)
    assert "LIVE BUY" in await e.consider(Signal("scalp", MINT, "m"))
    p, = e.store.open_positions()
    assert not p.paper and p.qty == world.tokens
    await e.sell(p, 1, "x")
    assert world.tokens == 0 and not e.store.open_positions()


async def test_lost_reply_is_settled_from_chain_without_sending_twice(world):
    world.execute_mode = "lost_reply"
    e = engine(world, live=True, live_min_trades=0)
    assert "LIVE BUY" in await e.consider(Signal("scalp", MINT, "m"))
    assert world.executed == 1 and e.store.open_positions()[0].qty == world.tokens


async def test_failed_live_buy_leaves_nothing_behind(world):
    world.execute_mode = "fail"
    e = engine(world, live=True, live_min_trades=0)
    assert "did not go through" in await e.consider(Signal("scalp", MINT, "m"))
    assert not e.store.open_positions() and not e.store.pending()


async def test_blackout_buy_is_kept_and_recovered(world):
    world.execute_mode = "blackout"
    e = engine(world, live=True, live_min_trades=0)
    assert "UNCLEAR" in await e.consider(Signal("scalp", MINT, "m"))
    assert len(e.store.pending()) == 1
    world.rpc_down = False
    await e.recover()
    assert e.store.pending()  # too soon to judge
    e.store.db.execute("UPDATE positions SET opened=opened-200")
    await e.recover()
    assert e.store.open_positions()[0].qty == world.tokens


async def test_live_never_touches_tokens_you_already_hold(world):
    world.tokens = 123
    e = engine(world, live=True, live_min_trades=0)
    assert "already holds" in await e.consider(Signal("scalp", MINT, "m"))
    assert world.executed == 0


async def test_token_sold_by_hand_is_dropped_and_not_learned_from(world):
    e = engine(world, live=True, live_min_trades=0)
    await e.consider(Signal("scalp", MINT, "m"))
    world.tokens = 0
    await e.sell(e.store.open_positions()[0], 1, "x")
    assert e.store.open_positions()  # fresh buy: could be a lagging node
    e.store.db.execute("UPDATE positions SET opened=opened-200")
    await e.sell(e.store.open_positions()[0], 1, "x")
    assert not e.store.open_positions() and e.learner.stats("strategy", "scalp").n == 0


def test_live_needs_key_and_confirmation(world):
    for s in (Secrets(), Secrets(private_key=str(KEY)), Secrets(private_key="junk", live_confirm=LIVE_PHRASE)):
        with pytest.raises(ConfigError) as err:
            Engine(Config(mode="live"), s, Store(":memory:"), world)
        assert str(KEY) not in str(err.value) and "junk" not in str(err.value)
    assert "private" not in repr(Secrets(private_key="hunter2")) and "hunter2" not in repr(Secrets(private_key="hunter2"))


def test_signing_fills_only_our_slot():
    other = Keypair()
    out = VersionedTransaction.from_bytes(base64.b64decode(sign(swap_tx(KEY, other), KEY)))
    keys = out.message.account_keys
    mine = out.signatures[keys.index(KEY.pubkey())]
    assert mine.verify(KEY.pubkey(), to_bytes_versioned(out.message))
    assert out.signatures[keys.index(other.pubkey())] == Signature.default()
    with pytest.raises(TradeFailed):
        sign(swap_tx(other), KEY)
    assert load_keypair(str(list(bytes(KEY)))) == KEY


# ---------- following traders ----------
def test_parse_swap_variants():
    buy = parse_swap(tx(WALLET, 0, 1000, -LAMPORTS), WALLET, 200)
    assert (buy.side, buy.qty, buy.lamports) == ("buy", 1000, LAMPORTS)
    sell = parse_swap(tx(WALLET, 1000, 500, LAMPORTS), WALLET, 200)
    assert sell.side == "sell" and sell.fraction == 0.5
    # paid in USDC with someone else covering the network fee, as wallet apps often do
    usdc = parse_swap(tx(WALLET, 0, 1000, 0, payer=False, usdc=-100_000_000), WALLET, 200)
    assert usdc.side == "buy" and usdc.lamports == pytest.approx(LAMPORTS / 2)
    assert parse_swap(tx(WALLET, 0, 1000, 0), WALLET, 200) is None          # airdrop
    assert parse_swap(tx(WALLET, 0, 1000, -2_000_000), WALLET, 200) is None  # rent only
    bad = tx(WALLET, 0, 1000, -LAMPORTS)
    bad["meta"]["err"] = {"x": 1}
    assert parse_swap(bad, WALLET, 200) is None


async def test_copy_feed_ignores_history_then_follows(world):
    e = engine(world)
    e.cfg.copy.leaders = [Leader("bob", WALLET)]
    e.cfg.copy.require_vet = False
    got = []
    feed = CopyFeed(e.cfg, e.store, e.rpc, e.jup, got.append)
    bob, now = e.cfg.copy.leaders[0], time.time()
    world.sigs = [{"signature": "old", "blockTime": now}]
    await feed.poll(bob)
    assert not got
    world.txs = {"b": tx(WALLET, 0, 1000, -LAMPORTS), "s": tx(WALLET, 1000, 0, LAMPORTS)}
    world.sigs = [{"signature": "s", "blockTime": now}, {"signature": "b", "blockTime": now}, *world.sigs]
    await feed.poll(bob)
    await feed.poll(bob)
    assert [type(g) for g in got] == [Signal, ExitSignal]
    assert got[0].leader_price == LAMPORTS / 1000 and got[1].fraction == 1.0
    world.sigs = [{"signature": "b", "blockTime": now}, {"signature": "odd", "blockTime": now - 99},
                  {"signature": "s", "blockTime": now}]
    await feed.poll(bob)  # an unreadable transaction does not block the next one
    assert type(got.pop()) is Signal and len(got) == 2
    feed.approved.clear()  # failed vetting: no more buys, sells still count
    feed.handle(bob, parse_swap(world.txs["b"], WALLET, 200))
    feed.handle(bob, parse_swap(world.txs["s"], WALLET, 200))
    assert [type(g) for g in got] == [Signal, ExitSignal, ExitSignal]


async def test_leader_selling_closes_only_positions_copied_from_them(world):
    e = engine(world)
    await e.consider(Signal("copy", MINT, "wallet:a"))
    await e.forced_exit(ExitSignal(MINT, 1.0, "leader-sold", "wallet:b"))
    assert e.store.open_positions()
    await e.forced_exit(ExitSignal(MINT, 1.0, "leader-sold", "wallet:a"))
    assert not e.store.open_positions()


def trades(n, gain=0.5, hold=600, start=0.0, gap=7200):
    out = []
    for i in range(n):
        t = start + i * gap
        out += [Swap("buy", f"m{i}", 100, LAMPORTS, 0, t), Swap("sell", f"m{i}", 100, LAMPORTS * (1 + gain), 1, t + hold)]
    return out


def test_grading_wallets():
    now = 10 ** 6
    assert grade(trades(15), now).ok
    why = lambda s: " ".join(grade(s, now).reasons)
    assert "need 10" in why(trades(3))
    assert "not profitable" in why(trades(15, gain=-0.1))
    assert "bot you cannot keep up" in why(trades(15, hold=5))
    bags = [Swap("buy", f"bag{i}", 1, 5 * LAMPORTS, 0, 100) for i in range(5)]
    assert "lost on unsold" in why(trades(15) + bags)
    # Still worth something: fine. Worth more than they paid: fine, but it is not profit.
    assert grade(trades(15) + bags, now, {f"bag{i}": 4 * LAMPORTS for i in range(5)}).ok
    g = grade(trades(15, gain=-0.1) + bags, now, {f"bag{i}": 50 * LAMPORTS for i in range(5)})
    assert not g.ok and g.unsold_gain_sol == 225
    lucky = [Swap("buy", "L", 1, LAMPORTS, 0, 0), Swap("sell", "L", 1, 100 * LAMPORTS, 1, 900)]
    assert "lucky" in why(trades(15) + lucky)
    assert "never seen being bought" in why(trades(15) + [Swap("sell", f"i{i}", 1, LAMPORTS, 1, 50) for i in range(20)])
    assert grade(trades(15) + [Swap("sell", f"i{i}", 1, LAMPORTS / 50, 1, 50) for i in range(20)], now).ok  # small change
    assert not grade([], now).ok


# ---------- X and news ----------
def test_addresses_and_tone():
    assert addresses(f"buy {MINT} now, pay with {WSOL} $SOL https://t.co/abc") == [MINT]
    assert addresses("0" * 40) == []
    assert (tone("Coin surges after listing"), tone("Listing halted after hack"), tone("hello")) == (1, -1, 0)


async def test_social_seeds_budget_and_signals(world):
    e, got = engine(world), []
    e.cfg.social.max_posts_per_day = 12
    f = SocialFeed(e.cfg, e.store, world, "t", got.append)
    world.posts = [{"id": "5", "author_id": "1", "text": MINT}]
    await f.poll(["bob"])
    assert not got and "since_id" not in world.queries[0]
    world.posts = [{"id": "6", "author_id": "1", "text": f"gm {MINT}"},
                   {"id": "7", "author_id": "1", "text": f"{MINT} is a scam"}]
    await f.poll(["bob"])
    assert [type(g) for g in got] == [Signal, ExitSignal] and world.queries[1]["since_id"] == "5"
    await f.poll(["bob"])
    assert len(world.queries) == 2  # daily budget is spent


def test_news():
    now = time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime())
    rss = f"<rss><channel><item><title>WIF surges</title><guid>1</guid><pubDate>{now}</pubDate></item></channel></rss>"
    cfg, got = Config(), []
    cfg.news.keywords = {"wif": MINT}
    f = NewsFeed(cfg, None, got.append)
    for _ in range(2):
        for item in parse_feed(rss.encode()):
            f.handle(*item)
    f.handle("2", "Wifi surges", time.time())
    f.handle("3", "WIF surges", time.time() - 9999)
    assert len(got) == 1 and got[0].mint == MINT
    with pytest.raises(ValueError):
        parse_feed(b'<!DOCTYPE x [<!ENTITY a "b">]><rss/>')


# ---------- small rules ----------
def test_exit_rules():
    r = Exits(20, 40, 0.5, 20, 60)
    p = lambda **k: Position(**{**dict(id=1, mint="m", strategy="s", source="x", paper=1, status="open", cost=100,
                             qty_initial=10, qty=10, proceeds=0, fees=0, opened=0, closed=None, peak=1,
                             tp_done=0, last_value=0, reason="", note=""), **k})
    assert exits.decide(p(), 1.0, 10, r) == (0.0, "")
    assert exits.decide(p(), 0.8, 10, r)[1] == "stop-loss"
    assert exits.decide(p(), 1.4, 10, r) == (0.5, "take-profit")
    assert exits.decide(p(tp_done=1), 1.0, 10, r)[1] == "breakeven-stop"
    assert exits.decide(p(tp_done=1, peak=2), 1.6, 10, r)[1] == "trailing-stop"
    assert exits.decide(p(), 1.0, 3600, r)[1] == "time-limit"


def test_filters_and_parsing():
    s = DexScreener.parse({"baseToken": {"address": MINT}, "liquidity": None, "txns": None})
    assert s.liquidity_usd is None and not scalp_ok(s, Config().scalp)
    f = SnipeFeed(Config(), None, None, None)
    f.on_launch({"mint": "a", "txType": "create", "solAmount": 50})
    f.on_launch({"mint": "b", "txType": "create", "solAmount": 1})
    f.on_launch({"mint": "c", "txType": "create", "solAmount": 1, "is_mayhem_mode": True})
    f.on_launch({"message": "subscribed"})
    assert list(f.waiting) == ["b"]
    assert top10_pct({"topHolders": [{"address": "p", "owner": "pool", "pct": 80}, {"address": "h", "pct": 3}],
                      "knownAccounts": {"pool": {"type": "AMM"}}}) == 3
    with pytest.raises(Unsafe):
        check_mint(None)


def test_config(tmp_path):
    cfg = load_config("config.example.toml")
    assert cfg.mode == "paper" and cfg.copy.exits.max_hold_min == 720
    c = _merge(Config(), {"copy": {"leaders": [{"name": "a", "address": "b"}]}}, "")
    assert c.copy.leaders == [Leader("a", "b")]
    for bad in ({"risk": {"trade_soll": 1}}, {"risk": {"trade_sol": "1"}}, {"risk": 1}):
        with pytest.raises(ConfigError):
            _merge(Config(), bad, "")
    for bad in ({"mode": "yolo"}, {"risk": {"trade_sol": 5}}, {"risk": {"daily_loss_sol": 0}}):
        with pytest.raises(ConfigError):
            validate(_merge(Config(), bad, ""))


async def test_whole_bot_runs_and_sell_all_works(world, tmp_path):
    e = engine(world)
    e.cfg.exit_poll_s = 0.01
    e.feeds = lambda: {}
    task = asyncio.create_task(e.run())
    e.emit(Signal("copy", MINT, "w"))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if e.store.open_positions():
            break
    assert e.store.open_positions()
    e.store.set("flatten", True)
    for _ in range(200):
        await asyncio.sleep(0.01)
        if not e.store.open_positions() and not e.store.get("flatten"):
            break
    assert not e.store.open_positions() and not e.store.get("flatten")
    task.cancel()


# ---------- discovering traders ----------
def test_discovery_filters():
    now = time.time()
    assert human_pace([{"blockTime": now - i * 3600} for i in range(100)])
    assert not human_pace([{"blockTime": now - i} for i in range(1000)])
    assert not human_pace([{"blockTime": now}] * 5)
    busy = dict(liquidity_usd=60000, buys_m5=1200, sells_m5=300)
    assert not organic(Snapshot(MINT, volume_m5=4000, **busy)) and organic(Snapshot(MINT, volume_m5=90000, **busy))
    assert promising(grade(trades(5), 10 ** 6))
    assert not promising(grade(trades(5, gain=-0.2), 10 ** 6))


async def test_discovery_finds_a_trader_whose_fee_was_paid_by_an_app(world):
    e = engine(world)
    t = tx(WALLET, 0, 1000, -LAMPORTS, payer=False)
    t["transaction"]["message"]["accountKeys"] = [{"pubkey": "x", "signer": True}, {"pubkey": WALLET, "signer": True}]
    world.txs, world.sigs = {"b": t}, [{"signature": "b"}]
    assert await traders_of(e.rpc, "pool", MINT, 200) == [WALLET]


def test_big_old_coins_get_a_looser_holder_limit():
    report = {"score_normalised": 1, "topHolders": [{"address": "exchange", "pct": 45}]}
    big = Snapshot(MINT, market_cap_usd=2e8, age_min=400 * 1440)
    check_report(report, Config().safety, big)
    for other in (Snapshot(MINT, market_cap_usd=2e8, age_min=60), Snapshot(MINT, market_cap_usd=1e6, age_min=400 * 1440)):
        with pytest.raises(Unsafe):
            check_report(report, Config().safety, other)


async def test_http_slows_down_when_throttled_and_gives_up_on_real_errors(monkeypatch):
    h, limiter, answers = Http(), Limiter(1000), [(429, b""), (429, b""), (200, b"{}")]
    monkeypatch.setattr(Limiter, "slow_down", lambda self: setattr(self, "gap", self.gap * 2))

    async def once(*a):
        return answers.pop(0)
    monkeypatch.setattr(h, "_once", once)
    assert await h.json("https://x.test/", limiter=limiter) == {}
    assert limiter.gap > limiter.base
    answers[:] = [(404, b"no")]
    with pytest.raises(HttpError):
        await h.json("https://x.test/", limiter=limiter)
    answers[:] = [(429, b"")]
    with pytest.raises(HttpError):  # a trade is sent once, whatever the answer
        await h.fetch("https://x.test/", limiter=limiter, tries=1)


async def test_whole_search_recommends_only_good_wallets(world, monkeypatch):
    e, now = engine(world), time.time()
    world.sigs = [{"signature": f"{i}{side}", "blockTime": now - i * 7200} for i in range(15) for side in "sb"]
    for i in range(15):
        for side, before, after, money in (("b", 0, 1000, -LAMPORTS), ("s", 1000, 0, 2 * LAMPORTS)):
            t = tx(WALLET, before, after, money, ts=now - i * 7200 + (600 if side == "s" else 0))
            t["transaction"]["message"]["accountKeys"] = [{"pubkey": WALLET, "signer": True}, {"pubkey": "x"}]
            for rows in ("preTokenBalances", "postTokenBalances"):  # a different coin each time
                t["meta"][rows] = [{**b, "mint": f"coin{i}" if i and b["mint"] == MINT else b["mint"]}
                                   for b in t["meta"][rows]]
            world.txs[f"{i}{side}"] = t

    async def trending():
        return [MINT]
    monkeypatch.setattr(e.dex, "trending", trending)
    monkeypatch.setattr(DexScreener, "parse", staticmethod(lambda p: Snapshot(
        MINT, pair="pool", liquidity_usd=9e4, volume_m5=9e4, buys_m5=90)))
    (wallet, g), = await find(e.rpc, e.jup, e.dex, 200, 5, want=1)
    assert wallet == WALLET and g.tokens_closed == 15 and g.realized_sol == pytest.approx(15)


async def test_reading_a_record_survives_being_cut_off(world, monkeypatch):
    monkeypatch.setattr(chain, "PAUSE_S", 0)
    e = engine(world)
    world.txs, world.sigs = {"b": tx(WALLET, 0, 1000, -LAMPORTS)}, [{"signature": "b"}]
    real, failures = e.rpc.transaction, [429, 503, 0]

    async def flaky(sig):
        if failures:
            raise HttpError("rpc", failures.pop())
        return await real(sig)
    monkeypatch.setattr(e.rpc, "transaction", flaky)
    assert len(await chain.history(e.rpc, WALLET, 10, 200)) == 1
    failures[:] = [403]
    with pytest.raises(HttpError):  # a refusal is not a hiccup
        await chain.history(e.rpc, WALLET, 10, 200)


async def test_spam_does_not_hide_real_trades(world):
    e, now = engine(world), time.time()
    spam = [{"signature": f"spam{i}", "blockTime": now - i} for i in range(200)]
    trade = {"signature": "real", "blockTime": now - 500}
    lists = {WALLET: [*spam, trade], chain.money_account(WALLET, USDC): [trade], chain.money_account(WALLET, WSOL): []}
    world.txs = {s["signature"]: tx(WALLET, 0, 1000, 0) for s in spam} | {"real": tx(WALLET, 0, 1000, 0, usdc=-10 ** 8)}

    async def signatures(address, limit, until=None, before=None):
        return lists[address]
    e.rpc.signatures = signatures
    cache = {}
    assert [s.side for s in await chain.history(e.rpc, WALLET, 50, 200, cache)] == ["buy"]
    assert len(cache) <= chain.SAMPLE + 1  # almost no spam was read
    # A wallet that pays in plain SOL is not misjudged: everything is read instead.
    world.txs = {k: tx(WALLET, 0, 1000, -LAMPORTS) for k in world.txs}
    assert len(await chain.history(e.rpc, WALLET, 50, 200)) == 50


# ---------- Jarvis ----------
async def client(e):
    from aiohttp.test_utils import TestClient, TestServer
    j = Jarvis(e)
    c = TestClient(TestServer(j.app()))
    await c.start_server()
    return j, c, {"Host": f"127.0.0.1:{j.cfg.port}", "X-Jarvis": j.token}


async def test_jarvis_only_answers_its_own_page(world):
    j, c, good = await client(engine(world))
    try:
        assert (await c.get("/", headers={"Host": "evil.example"})).status == 403
        assert (await c.get("/api/state", headers={"Host": good["Host"]})).status == 403
        assert (await c.post("/api/command", json={"text": "pause"}, headers={"Host": good["Host"], "X-Jarvis": "x"})).status == 403
        assert not j.store.get("halt")
        page = await c.get("/", headers={"Host": good["Host"]})
        assert j.token in await page.text() and "__NONCE__" not in page.headers["Content-Security-Policy"]
        s = await (await c.get("/api/state", headers=good)).json()
        assert s["mode"] == "paper" and "key" not in str(s).lower()
        r = await (await c.post("/api/command", json={"text": "pause"}, headers=good)).json()
        assert "Paused" in r["reply"] and j.store.get("halt")
        assert (await c.post("/api/command", data="junk", headers=good)).status == 400
    finally:
        await c.close()


async def test_jarvis_commands(world):
    e = engine(world)
    j = Jarvis(e)
    assert "nothing to sell" in await j.answer("sell everything")
    await e.consider(Signal("scalp", MINT, "m"))
    assert "TEST" in await j.answer("what are you holding?")
    assert "Say yes" in await j.answer("sell everything") and not e.store.get("flatten")
    await j.answer("hello")  # anything but yes cancels it
    await j.answer("yes")
    assert not e.store.get("flatten")
    await j.answer("sell all")
    assert "Selling everything" in await j.answer("yes") and e.store.get("flatten")
    await j.answer("resume")
    assert not e.store.get("flatten") and not e.store.get("halt")
    await j.answer("why did you stop buying?")
    assert not e.store.get("halt")  # a question is not an order
    assert "cannot switch on real money" in await j.answer("go live now") and e.cfg.mode == "paper"
    assert "passes my safety checks" in await j.answer(f"check {MINT}")
    await j.answer(f"follow {WALLET} as bob")
    assert j.followed()[0]["name"] == "bob" and j.followed()[0]["state"] == "checking"
    assert "Stopped following 1" in await j.answer("stop following bob") and not e.store.get("halt")
    for odd in ("", "🤷", "a" * 300, "<script>"):
        assert await j.answer(odd)


async def test_jarvis_is_honest_about_luck(world):
    e = engine(world)
    j = Jarvis(e)
    assert "nothing to judge" in j.report()
    closed_trade(e.store, 5)
    for _ in range(9):
        closed_trade(e.store, -0.01)
    assert "Luck is carrying it" in await j.answer("are we profitable?")
    assert len(j.curve(True)) == 20 and j.curve(True)[-1][1] == pytest.approx(4.91)
    closed_trade(e.store, -9)
    assert "it is losing" in j.report()


async def test_jarvis_watches_the_fomo_wallet_and_ignores_fake_values(world, monkeypatch, caplog):
    e = engine(world)
    j = Jarvis(e)
    j.sol_usd, price = 100.0, {"now": 1.0}

    async def holdings(owner):
        return {USDC: 50.0, MINT: 100.0, "SPAM": 1e12}
    monkeypatch.setattr(e.rpc, "holdings", holdings)

    async def snapshots(mints):
        return {MINT: Snapshot(MINT, "REAL", liquidity_usd=90000, price_usd=price["now"]),
                "SPAM": Snapshot("SPAM", "SPAM", liquidity_usd=900, price_usd=1.0)}
    monkeypatch.setattr(e.dex, "snapshots", snapshots)
    assert "public Solana address" in await j.answer("how is my fomo wallet")
    await j.answer(f"watch my wallet {WALLET}")
    await j.refresh_fomo()
    assert j.fomo["total"] == pytest.approx(500 + 50 + 100) and len(j.fomo["coins"]) == 1
    price["now"] = 0.6
    await j.refresh_fomo()
    await j.refresh_fomo()
    assert [r.getMessage() for r in caplog.records if "ALERT" in r.getMessage()] == [
        "ALERT: REAL in your fomo wallet is down 40 percent."]


async def test_wallet_mistakes_get_a_clear_answer(world, monkeypatch):
    e = engine(world)
    j = Jarvis(e)
    j.sol_usd, other = 100.0, str(Pubkey.from_bytes(bytes([8] * 32)))
    e.cfg.jarvis.fomo_wallet = WALLET
    monkeypatch.setattr(j, "job", lambda coro: coro.close())

    async def holdings(owner):
        if owner == WALLET:
            j.set_fomo(other)  # the user switches while the first wallet is being read
        return {USDC: 50.0}

    async def snapshots(mints):
        return {}
    monkeypatch.setattr(e.rpc, "holdings", holdings)
    monkeypatch.setattr(e.dex, "snapshots", snapshots)
    await j.refresh_fomo()
    assert j.fomo == {} and "still reading" in await j.answer("how is my fomo wallet")
    assert j.state(0)["fomo"] == {"address": other, "reading": True}
    await j.refresh_fomo()
    assert j.fomo["address"] == other and "dollars" in await j.answer("how is my fomo wallet")

    # Stopping the watch must not pause the bot, and must win over the config file.
    assert "no longer watch" in await j.answer("stop watching my wallet")
    assert not e.store.get("halt") and j.fomo_address() == "" and j.fomo == {}
    assert "Paused" in await j.answer("stop trading my wallet") and e.store.get("halt")

    key = "5" * 88
    for text in (key, f"watch my wallet {key}"):
        assert "private key" in await j.answer(text)
    assert key not in str(e.store.db.execute("SELECT * FROM kv").fetchall())
    assert "not a Solana one" in await j.answer("watch my wallet 0x742d35Cc6634C0532925a3b844Bc454e4438f44e")
    assert "not a complete" in await j.answer(f"watch my wallet {WALLET[:28]}")
    assert j.fomo_address() == ""

    async def no_mint(mint, lamports):
        raise Unsafe("not a token address")
    monkeypatch.setattr(e.safety, "check", no_mint)
    assert "watch my wallet" in await j.answer(WALLET)


async def test_missing_rugcheck_report_is_explained_plainly(world):
    e = engine(world)

    async def none(mint):
        raise HttpError("api.rugcheck.xyz", 400, "{}")
    e.safety.rug.report = none
    assert await e.consider(Signal("snipe", MINT, "p")) == "skip: RugCheck has no report on it yet"


def test_jarvis_speech():
    assert spoken("LIVE BUY <b>DOGE</b>! for 0.0500 SOL") == "Bought bDOGEb for 0.050 real SOL."
    assert spoken("PAPER SELL 50% of X for 0.1 SOL: take-profit") == "Sold half of X for 0.100 practice SOL, taking profit."
    assert spoken("news: something") is None


async def test_following_someone_new_needs_no_restart(world):
    e = engine(world)
    e.cfg.copy.require_vet = False
    feed = CopyFeed(e.cfg, e.store, e.rpc, e.jup, lambda s: None)
    task = asyncio.create_task(feed.run())
    await asyncio.sleep(0)
    e.store.set("leaders", {WALLET: "bob"})
    for _ in range(80):
        await asyncio.sleep(0.05)
        if WALLET in feed.approved:
            break
    assert WALLET in feed.approved
    task.cancel()


async def test_judge_prices_what_is_unsold(world):
    e, now = engine(world), time.time()
    world.txs = {"b": tx(WALLET, 0, 10 ** 7, -LAMPORTS, ts=now - 2 * 86400)}
    world.sigs = [{"signature": "b", "blockTime": now - 2 * 86400}]
    world.price, world.spread = 75.0, 0  # 0.75 SOL offered for a bag that cost 1
    g = await chain.judge(e.rpc, e.jup, WALLET, 50, 200.0)
    assert g.stuck_sol == pytest.approx(0.25)
    world.price = 5000.0  # a big coin that went up is a gain, however large the bag
    g = await chain.judge(e.rpc, e.jup, WALLET, 50, 200.0)
    assert g.stuck_sol == 0 and g.unsold_gain_sol == pytest.approx(49)
    world.routes = False  # nobody buys it any more
    assert (await chain.judge(e.rpc, e.jup, WALLET, 50, 200.0)).stuck_sol == pytest.approx(1)


def test_a_winner_nobody_can_copy_does_not_pass():
    def jumpy(n, jump, then, wait=3):
        """Buys, sells half `wait` seconds later at `jump`, and the rest ten minutes on at `then`."""
        out = []
        for i in range(n):
            t = i * 7200
            out += [Swap("buy", f"m{i}", 100, LAMPORTS, 0, t), Swap("sell", f"m{i}", 50, LAMPORTS * jump / 2, .5, t + wait),
                    Swap("sell", f"m{i}", 50, LAMPORTS * then / 2, 1, t + 600)]
        return out
    why = lambda s: " ".join(grade(s, 10 ** 6).reasons)
    assert "too fast to copy" in why(jumpy(15, 1.5, 1.5))      # up 50% before a copier is in
    g = grade(jumpy(15, 1.1, 1.0), 10 ** 6)                    # they win, whoever follows does not
    assert g.realized_sol > 0 and g.win_rate == 1 and g.copy_gain < 0 and "copying them loses" in why(jumpy(15, 1.1, 1.0))
    assert "lucky trades" in why(jumpy(12, 1.0, 1.05) + [x for i in range(3) for x in (
        Swap("buy", f"L{i}", 1, LAMPORTS, 0, i), Swap("sell", f"L{i}", 1, 2 * LAMPORTS, 1, i + 900))])
    g = grade(trades(15), 10 ** 6)
    assert g.ok and g.copied == 15 and 0.35 < g.copy_gain < 0.43


# ---------- automatic sizing ----------
def test_sizes_follow_the_account(world):
    e = engine(world)
    size = lambda sol, factor=1: e.risk.size(True, int(sol * LAMPORTS), factor) / LAMPORTS
    assert size(1.0) == pytest.approx(0.1)          # 10% of the account
    assert size(1.0, 1.5) == pytest.approx(0.15)    # more on what works
    assert size(500) == pytest.approx(0.2)          # the ceiling holds however rich it gets
    small = size(0.21)
    assert 0.05 < small < 0.052                     # raised until fees are 6%, not 14%
    assert 0.00304 / small == pytest.approx(0.06, rel=0.01)
    with pytest.raises(Exception, match="too small"):
        size(0.1)


def test_a_small_account_stops_after_a_bad_day(world):
    e = engine(world)
    closed_trade(e.store, -0.07)
    with pytest.raises(Exception, match="daily loss"):  # 0.07 of 0.21 lost, though the SOL ceiling is 0.30
        e.risk.size(True, int(0.14 * LAMPORTS), 1)


def test_a_deposit_does_not_restart_real_trading_the_same_day(world):
    e = engine(world)
    e.store.db.execute("INSERT INTO fills(position,ts,side,paper,lamports,qty,pnl) VALUES(1,?,'sell',0,1,1,?)",
                       (time.time(), -0.07 * LAMPORTS))
    for cash in (0.14, 5.0):  # the second time, 5 SOL was paid in
        with pytest.raises(Exception, match="daily loss"):
            e.risk.size(False, int(cash * LAMPORTS), 1)
    e.store.set("limit_hit", time.time() - 90000)
    assert e.risk.size(False, 5 * LAMPORTS, 1)  # a new day


async def test_used_up_practice_account_is_refilled_and_counted(world, caplog):
    e = engine(world)
    e.cfg.risk.paper_bankroll_sol = 0.21
    closed_trade(e.store, -0.1)
    e.store.db.execute("UPDATE fills SET ts=ts-90000")
    assert "PAPER BUY" in await e.consider(Signal("scalp", MINT, "m"))
    assert e.store.get("paper_refills") == 1 and "used up" in caplog.text
    assert "running dry 1 time" in await Jarvis(e).answer("how big are your trades?")
    assert Jarvis(e).book(True)["account"] == pytest.approx(0.32, abs=0.01)


# ---------- news radar ----------
class FakeMarket:
    def __init__(self, *snaps):
        self.snaps, self.price = list(snaps), {}

    async def search(self, text):
        return self.snaps

    async def snapshots(self, mints):
        return {s.mint: s for s in self.snaps if s.mint in mints and s.price_usd}


class FakeRug:
    def __init__(self, **over):
        self.r = {"score_normalised": 1, "totalHolders": 900, "markets": [{"lp": {"lpLockedPct": 100, "baseUSD": 5}}],
                  "topHolders": [{"owner": f"o{i}", "address": f"a{i}", "pct": 2.5 - i / 5} for i in range(10)]} | over

    async def report(self, mint):
        return self.r


def coin(**over):
    from memebot.models import Snapshot
    return Snapshot(**(dict(mint=MINT, symbol="RUPEE", name="Rupee", pair="P", liquidity_usd=60000, market_cap_usd=400000,
                            price_usd=1.0, volume_h24=90000, change_h24=20, created=time.time() - 86400) | over))


def radar(tmp_path, market, rug, event=9):
    from memebot.config import Radar as Cfg, SafetyCfg
    from memebot.radar import Radar
    from memebot.store import Store
    f = tmp_path / "stories.toml"
    f.write_text(f'[[story]]\nstage="coming"\ntitle="Zelda"\nnames=["Rupee"]\nevent={event}\nwhen=2027-04-30\n')
    r = Radar(Cfg(stories=str(f)), SafetyCfg(), Store(":memory:"), None, market, rug)
    r.gecko.off_until = float("inf")
    return r


async def test_radar_picks_a_clean_coin_and_keeps_score(tmp_path):
    market = FakeMarket(coin())
    r = radar(tmp_path, market, FakeRug())
    out = await r.scan()
    assert [c["mint"] for c in out["top"]] == [MINT] and not out["top"][0]["flags"]
    assert out["top"][0]["change7"] is None  # no price history here: said, not guessed
    market.snaps[0].price_usd = 2.1
    out = await r.scan()
    assert r.lessons()["hits"] == 1 and "RUPEE was a hit" in out["new"]
    from memebot.radar import report
    text = report(out, r.rows(), r.lessons())
    assert "hit rate 1 of 1" in text and "7 days not found" in text and MINT in text


async def test_radar_counts_misses_and_vanished_coins(tmp_path):
    market = FakeMarket(coin())
    r = radar(tmp_path, market, FakeRug())
    await r.scan()
    r.store.db.execute("UPDATE picks SET ts=ts-?", (8 * 86400,))
    market.snaps[0].price_usd = 50  # doubled, but after the seven days
    await r.settle()
    assert [p["state"] for p in r.rows()] == ["miss"]


@pytest.mark.parametrize("snap,rug,flag", [
    ({}, {"mintAuthority": "x"}, "mint"), ({}, {"freezeAuthority": "x"}, "freeze"),
    ({}, {"markets": [{"lp": {"lpLockedPct": 10}}]}, "unlocked"), ({}, {"graphInsidersDetected": 12}, "linked"),
    ({}, {"topHolders": [{"owner": f"o{i}", "address": "a", "pct": 0.9} for i in range(12)]}, "linked"),
    ({}, {"topHolders": [{"owner": "o", "address": "a", "pct": 96.5}]}, "whales"),
    ({}, {"totalHolders": 7}, "empty"), ({"liquidity_usd": 0.00002}, {}, "thin")])
async def test_radar_never_picks_a_coin_with_a_serious_flag(tmp_path, snap, rug, flag):
    r = radar(tmp_path, FakeMarket(coin(**snap)), FakeRug(**rug), event=10)
    out = await r.scan()
    assert not out["top"] and flag in out["near"][0]["flags"]
    assert not r.lessons()["picks"] and r.rows()[0]["shown"] == 0  # followed quietly, to test the bar


async def test_radar_flags_a_coin_that_already_ran(tmp_path):
    out = await radar(tmp_path, FakeMarket(coin(change_h24=1200)), FakeRug(), event=10).scan()
    assert "ran" in out["near"][0]["flags"] and not out["top"]


async def test_watch_for_a_name_by_voice(world):
    j = Jarvis(engine(world))
    assert "on the watchlist" in await j.answer("Watch for Dacity Coin because GTA is out")
    assert j.store.get("stories")[0]["why"] == "GTA is out"
    assert await j.answer("stop watching for dacity coin") == "Removed it."
    assert "No scan yet" in await j.answer("scoreboard")


def test_shipped_stories_are_valid():
    from memebot.radar import load_stories
    assert len(load_stories(Path(__file__).parent.parent / "stories.toml")) > 10


# ---------- backtest ----------
def candles(*rows, start=600_000):
    return [[start + 60 * i, o, h, l, c, 1.0] for i, (o, h, l, c) in enumerate(rows)]


def test_replay_uses_the_real_selling_rules_and_costs():
    from memebot.backtest import Idea, Prices, replay
    cfg = Config()
    go = lambda rows, ex, size=0.0507: replay(Prices(candles(*rows)), Idea(600_000, MINT, "snipe", True), ex, cfg.risk, size * LAMPORTS)
    flat = go([(1, 1, 1, 1)] * 10, Exits(30, 80, .5, 30, 5))
    assert flat.reason == "time-limit" and 5 <= flat.minutes < 5.2
    assert flat.gain == pytest.approx(0.985 ** 2 * 0.9875 ** 2 - 1 - 0.00304 / 0.0507, abs=1e-3)  # a flat coin still costs 11%
    drop = go([(1, 1, 1, 1), (1, 1, .2, .2)], Exits(30, 80, .5, 30, 5))
    assert drop.reason == "stop-loss" and drop.gain < -0.36  # the price falls past the stop before the bot looks again
    up = go([(1, 1, 1, 1), (1, 3, 1, 3), (3, 3, 1, 1)], Exits(30, 80, .5, 30, 30))
    assert up.reason == "trailing-stop" and up.gain > 0.5
    assert go([], Exits()) is None


async def test_backtest_replays_bought_and_skipped_ideas_once(world):
    from memebot.backtest import Backtest, ideas, report
    e, now = engine(world), time.time()
    old = now - 7200
    say = lambda mint, result, ts: e.store.db.execute(
        "INSERT INTO decisions(ts,strategy,mint,source,result) VALUES(?,'snipe',?,'p',?)", (ts, mint, result))
    say("A", "PAPER BUY A for 0.05 SOL", old)
    say("A", "skip: traded recently", old + 60)
    say("B", "skip: daily loss limit reached", old)
    say("C", "skip: RugCheck risk 80 above 40", old)
    say("NEW", "PAPER BUY NEW for 0.05 SOL", now)   # still running, so not judged yet
    assert [(i.mint, i.wanted) for i in ideas(e.store, 3600)] == [("A", True), ("B", True), ("C", False), ("NEW", True)]
    asked = []

    class History:
        async def pools(self, mint):
            return [Snapshot(mint, pair=mint + "1"), Snapshot(mint, pair=mint + "2")]

        async def minutes(self, pool, start, stop):
            asked.append(pool)
            loud = pool.endswith("2")  # the coin moved to its second pool, where it doubled
            up = lambda i: 1 + loud * (i > 15)
            return [[start + 60 * i, up(i - 1), up(i), up(i - 1), up(i), 1 + loud] for i in range(60)] if pool[0] != "B" else []
    b = Backtest(e.cfg, e.store, None)
    b.gecko = b.dex = History()
    r = await b.run()
    s = r["strategies"]["snipe"]
    assert r["ideas"] == 3 and r["missing"] == 1 and s["now"]["n"] == 1 and s["refused"]["n"] == 1
    assert s["now"]["mean"] > 0 and "too few trades to judge" in report(r)
    j = Jarvis(e)
    assert "too few trades" in await j.answer("what did the backtest say?") and j.state(0)["backtest"]["rows"][0]["n"] == 1
    n = len(asked)
    await b.run()
    assert [x[0] for x in asked[n:]] == ["B", "B"]  # what was found is kept


async def test_a_strategy_that_loses_in_the_backtest_is_benched(world):
    e = engine(world)
    row = lambda n, mean: {"ts": time.time(), "strategies": {"scalp": {"now": {"n": n, "wins": 1, "mean": mean, "without_best": mean}}}}
    e.store.set("backtest", row(40, -0.08))
    assert "benched" in await e.consider(Signal("scalp", MINT, "m"))
    from memebot.backtest import ideas
    assert ideas(e.store, 3600)[0].wanted  # still recorded, so it can earn its way back
    e.store.set("backtest", row(12, -0.08))  # too few trades to condemn it
    assert "PAPER BUY" in await e.consider(Signal("scalp", MINT, "m"))


async def test_a_coin_seen_twice_keeps_both_price_histories(world):
    from memebot.backtest import SCHEMA, Idea, history
    e = engine(world)
    e.store.db.executescript(SCHEMA)
    calls = []

    class Fake:
        async def pools(self, mint):
            return [Snapshot(mint, pair="p")]

        async def minutes(self, pool, start, stop):
            calls.append(start)
            return [[start, 1, 1, 1, 1, 1]]
    for ts in (10_000, 90_000, 10_000, 90_000):
        rows = await history(Fake(), Fake(), e.store, Idea(ts, MINT, "scalp", True), ts + 900)
        assert rows[0][0] == ts - 600
    assert len(calls) == 2
