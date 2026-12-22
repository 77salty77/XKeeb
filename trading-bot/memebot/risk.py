"""Money limits. These decide the size of a trade, or refuse it."""
from __future__ import annotations

from .config import LAMPORTS, Risk
from .store import Store, day_start


class Refused(Exception):
    pass


class RiskManager:
    def __init__(self, cfg: Risk, store: Store):
        self.cfg, self.store = cfg, store

    def equity(self, paper: bool, cash: int) -> float:
        """Everything the account would be worth if it sold now."""
        return cash + sum(p.last_value for p in self.store.open_positions(paper))

    def check_losses(self, paper: bool, cash: int) -> None:
        if self.store.get("halt"):
            raise Refused("stopped by you")
        if not paper and self.store.get("limit_hit") == day_start():
            raise Refused("daily loss limit reached")
        open_pos = self.store.open_positions(paper)
        # Open losses count against the limits; open gains do not offset anything.
        floating = sum(min(0, p.last_value - p.remaining_cost) for p in open_pos)
        realized = self.store.realized(paper, day_start())
        today = realized + floating
        limit = self.cfg.daily_loss_sol * LAMPORTS
        if self.cfg.auto_size:
            this_morning = self.equity(paper, cash) - today
            limit = min(limit, this_morning * self.cfg.daily_loss_pct / 100)
        if today <= -limit:
            # Real money stays stopped for the day, even if a deposit makes the loss look smaller.
            if not paper:
                self.store.set("limit_hit", day_start())
            raise Refused("daily loss limit reached")
        total = self.store.realized(paper) - self.store.get("loss_base_live", 0) + floating
        # The total limit guards real money. Paper keeps going so there is something to learn.
        if not paper and total <= -self.cfg.total_loss_sol * LAMPORTS:
            raise Refused("total loss limit reached; review, then use `resume`")

    def smallest(self) -> float:
        """Below this, fixed fees eat too much of the trade to be worth making."""
        c = self.cfg
        return (2 * c.network_fee_sol + c.token_account_rent_sol) * LAMPORTS / (c.max_fee_pct / 100)

    def too_small(self, paper: bool, cash: int) -> bool:
        return self.cfg.auto_size and self.smallest() > self.equity(paper, cash) * self.cfg.max_trade_pct / 100

    def size(self, paper: bool, cash: int, factor: float) -> int:
        c = self.cfg
        self.check_losses(paper, cash)
        open_pos = self.store.open_positions(paper)
        if len(open_pos) >= c.max_open_positions:
            raise Refused("too many open positions")
        exposure = sum(p.remaining_cost for p in open_pos)
        fees = (c.network_fee_sol + c.token_account_rent_sol) * LAMPORTS
        want, cap = c.trade_sol * factor * LAMPORTS, c.max_trade_sol * LAMPORTS
        exposure_cap, reserve, least = c.max_exposure_sol * LAMPORTS, c.reserve_sol * LAMPORTS, 0.01 * LAMPORTS
        if c.auto_size:
            equity, least = self.equity(paper, cash), self.smallest()
            if self.too_small(paper, cash):
                raise Refused("the account is too small: fees would eat any trade of a sensible size")
            want = max(equity * c.trade_pct / 100 * factor, least)
            cap = min(cap, equity * c.max_trade_pct / 100)
            exposure_cap = min(exposure_cap, equity * c.max_exposure_pct / 100)
            reserve = max(0.01 * LAMPORTS, min(reserve, equity / 10))
        amount = min(want, cap, exposure_cap - exposure, cash - reserve - fees)
        if amount < least - 1:
            raise Refused("not enough free money within your limits")
        return int(amount)
