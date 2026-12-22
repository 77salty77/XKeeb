"""Learns from finished trades which strategies and sources deserve money.

Deliberately simple: recent average return, pulled toward zero when there is little data.
A handful of memecoin trades cannot support anything cleverer.
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import Learning
from .store import Store

PRIOR_TRADES = 10       # imaginary break-even trades mixed into every average
MIN_MULT, MAX_MULT = 0.25, 1.5


@dataclass
class Stats:
    n: int
    mean: float      # plain average return per trade
    shrunk: float    # the cautious version decisions are based on
    wins: int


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
        if st.n < self.cfg.live_min_trades:
            return mult, False, f"{strategy} has {st.n}/{self.cfg.live_min_trades} test trades"
        if self.cfg.live_min_trades and st.mean <= 0:
            return mult, False, f"{strategy} is not profitable yet"
        return mult, True, "earned it"
