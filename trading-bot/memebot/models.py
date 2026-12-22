from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class Signal:
    strategy: str
    mint: str
    source: str                       # who or what caused it, e.g. "wallet:abc"
    confidence: float = 1.0
    ts: float = field(default_factory=time.time)
    leader_price: float | None = None  # lamports per raw token unit
    note: str = ""


@dataclass
class ExitSignal:
    """Sell a fraction of positions in `mint`; `source` None means any source."""
    mint: str
    fraction: float
    reason: str
    source: str | None = None


@dataclass
class Position:
    id: int
    mint: str
    strategy: str
    source: str
    paper: int
    status: str            # pending / open / closed
    cost: int              # lamports swapped in, without fees
    qty_initial: int       # raw token units
    qty: int
    proceeds: int
    fees: int
    opened: float
    closed: float | None
    peak: float            # best multiple of entry value seen
    tp_done: int
    last_value: int        # lamports the remainder would sell for
    reason: str
    note: str

    @property
    def remaining_cost(self) -> float:
        return self.cost * self.qty / self.qty_initial if self.qty_initial else 0.0

    @property
    def pnl(self) -> int:
        value = self.last_value if self.status == "open" else 0
        return self.proceeds + value - self.cost - self.fees


@dataclass
class Snapshot:
    mint: str
    symbol: str = "?"
    dex: str = ""
    pair: str = ""
    liquidity_usd: float | None = None
    market_cap_usd: float = 0
    price_usd: float = 0
    volume_m5: float = 0
    buys_m5: int = 0
    sells_m5: int = 0
    change_m5: float = 0
    change_h1: float = 0
    age_min: float = 0
    name: str = ""
    created: float = 0
    volume_h24: float = 0
    change_h24: float | None = None

    @property
    def buy_ratio(self) -> float:
        total = self.buys_m5 + self.sells_m5
        return self.buys_m5 / total if total else 0.0


@dataclass
class Quote:
    amount_in: int
    amount_out: int
    raw: dict = field(default_factory=dict)


@dataclass
class Fill:
    amount_in: int
    amount_out: int
    fees: int
    signature: str = ""
