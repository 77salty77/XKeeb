"""Paper and live execution behind the same two methods: buy and sell."""
from __future__ import annotations

import asyncio
import base64
import json
import logging

from solders.keypair import Keypair
from solders.message import to_bytes_versioned
from solders.transaction import VersionedTransaction

from .config import LAMPORTS, ConfigError, Risk
from .models import Fill, Quote
from .net import HttpError
from .services import WSOL, Jupiter, Rpc, num
from .store import Store

log = logging.getLogger("memebot.broker")


class TradeFailed(Exception):
    pass


class Unclear(Exception):
    """A live trade was sent and nobody could tell us what became of it."""


class Gone(Exception):
    """The wallet no longer holds the token (sold or moved by hand)."""


def load_keypair(text: str) -> Keypair:
    try:
        return Keypair.from_bytes(bytes(json.loads(text))) if text.startswith("[") \
            else Keypair.from_base58_string(text)
    except Exception:  # never let the key itself reach an error message
        raise ConfigError("SOLANA_PRIVATE_KEY is not a valid Solana private key") from None


def sign(tx_b64: str, key: Keypair) -> str:
    """Sign only our own slot; swaps from market makers carry other signers too."""
    tx = VersionedTransaction.from_bytes(base64.b64decode(tx_b64))
    msg = tx.message
    signers = msg.account_keys[:msg.header.num_required_signatures]
    if key.pubkey() not in signers:
        raise TradeFailed("transaction does not ask for this wallet's signature")
    sigs = list(tx.signatures)
    sigs[signers.index(key.pubkey())] = key.sign_message(to_bytes_versioned(msg))
    return base64.b64encode(bytes(VersionedTransaction.populate(msg, sigs))).decode()


class PaperBroker:
    paper = True

    def __init__(self, cfg: Risk, jup: Jupiter, store: Store):
        self.cfg, self.jup, self.store = cfg, jup, store
        self.keep = 1 - cfg.paper_slippage_pct / 100

    async def cash(self) -> int:
        return self.store.paper_cash(round(self.cfg.paper_bankroll_sol * LAMPORTS))

    async def buy(self, mint: str, lamports: int, expected: Quote) -> Fill:
        # Re-quote: the price moved while the checks ran, exactly as it would live.
        q = await self.jup.order(WSOL, mint, lamports)
        fee = (self.cfg.network_fee_sol + self.cfg.token_account_rent_sol) * LAMPORTS
        return Fill(lamports, int(q.amount_out * self.keep), round(fee))

    async def sell(self, mint: str, qty: int, opened: float = 0) -> Fill:
        q = await self.jup.order(mint, WSOL, qty)
        return Fill(qty, int(q.amount_out * self.keep), round(self.cfg.network_fee_sol * LAMPORTS))


class LiveBroker:
    paper = False
    settle_s = 90       # longer than a Solana transaction can stay valid
    poll_s = 3

    def __init__(self, cfg: Risk, jup: Jupiter, rpc: Rpc, key: Keypair):
        self.cfg, self.jup, self.rpc, self.key = cfg, jup, rpc, key
        self.address = str(key.pubkey())

    async def cash(self) -> int:
        return await self.rpc.balance(self.address)

    async def holding(self, mint: str) -> int:
        return await self.rpc.token_balance(self.address, mint)

    async def _swap(self, order: dict, settled) -> tuple[dict, int | None]:
        """Send once. If the answer is unclear, ask the chain instead of sending again."""
        if not order.get("transaction"):
            raise TradeFailed(f"no transaction built: {order.get('errorMessage') or order.get('errorCode')}")
        signed = sign(order["transaction"], self.key)
        try:
            res = await self.jup.execute(signed, order)
        except HttpError as e:
            log.warning("no clear answer from Jupiter (%s); checking the chain", e)
            res = {}
        known = False
        if res.get("status") == "Success":
            return res, None
        for _ in range(max(1, int(self.settle_s / self.poll_s))):
            await asyncio.sleep(self.poll_s)
            try:
                amount = await settled()
            except HttpError:
                known = False
                continue
            known = True
            if amount is not None:
                return res, amount
        if not known:
            raise Unclear("trade was sent but the Solana RPC is not answering")
        raise TradeFailed(f"swap did not go through: {res.get('error') or res.get('code') or 'unknown'}")

    async def buy(self, mint: str, lamports: int, expected: Quote) -> Fill:
        if await self.holding(mint):
            raise TradeFailed("wallet already holds this token; leaving your own position alone")
        q = await self.jup.order(WSOL, mint, lamports, self.address, self.cfg.slippage_bps)
        if q.amount_out < expected.amount_out * (1 - self.cfg.slippage_bps / 10_000):
            raise TradeFailed("price got worse while checking")

        async def arrived():
            return await self.holding(mint) or None

        res, seen = await self._swap(q.raw, arrived)
        got = seen or int(num(res.get("outputAmountResult"))) or q.amount_out
        fee = (self.cfg.network_fee_sol + self.cfg.token_account_rent_sol) * LAMPORTS
        return Fill(lamports, got, round(fee), res.get("signature", ""))

    async def sell(self, mint: str, qty: int, opened: float = 0) -> Fill:
        before = await self.holding(mint)
        if before == 0:
            raise Gone(mint)
        qty = min(qty, before)
        q = await self.jup.order(mint, WSOL, qty, self.address)

        async def left():
            return q.amount_out if await self.holding(mint) < before else None

        res, seen = await self._swap(q.raw, left)
        got = seen or int(num(res.get("outputAmountResult"))) or q.amount_out
        return Fill(qty, got, round(self.cfg.network_fee_sol * LAMPORTS), res.get("signature", ""))
