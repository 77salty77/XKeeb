"""Money limits. These decide the size of a trade, or refuse it."""
from __future__ import annotations

from .config import LAMPORTS, Risk
from .store import Store, day_start


class Refused(Exception):
    pass


class RiskManager:
    def __init__(self, cfg: Risk, store: Store):
        self.cfg, self.store = cfg, store

    def check_losses(self, paper: bool) -> None:
        if self.store.get("halt"):
            raise Refused("stopped by you")
        open_pos = self.store.open_positions(paper)
        # Open losses count against the limits; open gains do not offset anything.
        floating = sum(min(0, p.last_value - p.remaining_cost) for p in open_pos)
        today = self.store.realized(paper, day_start()) + floating
        if today <= -self.cfg.daily_loss_sol * LAMPORTS:
            raise Refused("daily loss limit reached")
        key = f"loss_base_{'paper' if paper else 'live'}"
        total = self.store.realized(paper) - self.store.get(key, 0) + floating
        # The total limit guards real money. Paper keeps going so there is something to learn.
        if not paper and total <= -self.cfg.total_loss_sol * LAMPORTS:
            raise Refused("total loss limit reached; review, then use `resume`")

    def size(self, paper: bool, cash: int, factor: float) -> int:
        c = self.cfg
        self.check_losses(paper)
        open_pos = self.store.open_positions(paper)
        if len(open_pos) >= c.max_open_positions:
            raise Refused("too many open positions")
        exposure = sum(p.remaining_cost for p in open_pos)
        fees = (c.network_fee_sol + c.token_account_rent_sol) * LAMPORTS
        amount = min(c.trade_sol * factor * LAMPORTS, c.max_trade_sol * LAMPORTS,
                     c.max_exposure_sol * LAMPORTS - exposure,
                     cash - c.reserve_sol * LAMPORTS - fees)
        if amount < 0.01 * LAMPORTS:
            raise Refused("not enough free money within your limits")
        return int(amount)
