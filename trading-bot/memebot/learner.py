"""Learns from finished trades which strategies and sources deserve money.

Deliberately simple: recent average return, pulled toward zero when there is little data.
A handful of memecoin trades cannot support anything cleverer.
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import Learning
from .store import Store

PRIOR_TRADES = 10       # imaginary break-even trades mixed into every average
LUCKY = 3               # best trades ignored when asking whether a strategy really works
MIN_MULT, MAX_MULT = 0.25, 1.5


@dataclass
class Stats:
    n: int
    mean: float      # plain average return per trade
    shrunk: float    # the cautious version decisions are based on
    wins: int


@dataclass
class Proof:
    n: int
    wins: int
    total: int            # lamports, after fees
    without_best: int     # the same without the LUCKY best trades


def proof(pnls: list[int]) -> Proof:
    """One moonshot can make a losing method look good, so look at the rest on its own."""
    return Proof(len(pnls), sum(x > 0 for x in pnls), sum(pnls), sum(sorted(pnls)[:-LUCKY]))


class Learner:
    def __init__(self, cfg: Learning, store: Store):
        self.cfg, self.store = cfg, store

    def stats(self, column: str, value: str) -> Stats:
        # Cap wins at +200% so one moonshot cannot hide a losing strategy.
        r = [max(-1.0, min(2.0, p.pnl / p.cost))
             for p in self.store.closed(column, value, self.cfg.window) if p.cost]
        n = len(r)
        return Stats(n, sum(r) / n if n else 0.0, sum(r) / (n + PRIOR_TRADES),
                     sum(x > 0 for x in r))

    def losing(self, s: Stats) -> bool:
        return s.n >= self.cfg.mute_after_trades and s.mean <= 0

    def verdict(self, strategy: str, source: str) -> tuple[float, bool, str]:
        """(size multiplier, allowed to use real money, why)."""
        st, so = self.stats("strategy", strategy), self.stats("source", source)
        if self.losing(st):
            return MIN_MULT, False, f"{strategy} is losing ({st.mean:+.1%} over {st.n})"
        if self.losing(so):
            return MIN_MULT, False, f"{source} is losing ({so.mean:+.1%} over {so.n})"
        mult = max(MIN_MULT, min(MAX_MULT, 1 + 2 * (st.shrunk + so.shrunk)))
        need = self.cfg.live_min_trades
        if need:
            p = proof([x.pnl for x in self.store.closed("strategy", strategy, 100_000)])
            if p.n < need:
                return mult, False, f"{strategy} has {p.n}/{need} test trades"
            if st.mean <= 0 or p.without_best <= 0:
                return mult, False, f"{strategy} does not profit without its {LUCKY} luckiest trades"
        return mult, True, "earned it"
