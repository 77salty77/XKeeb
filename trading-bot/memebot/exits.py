from __future__ import annotations

from .config import Exits
from .models import Position


def decide(p: Position, multiple: float, now: float, rules: Exits) -> tuple[float, str]:
    """(fraction to sell, reason). `multiple` is current value / entry value of what is left."""
    peak = max(p.peak, multiple)
    # Once some profit is banked, the rest is not allowed to turn into a loss.
    floor = 1.0 if p.tp_done else 1 - rules.stop_loss_pct / 100
    if multiple <= floor:
        return 1.0, "breakeven-stop" if p.tp_done else "stop-loss"
    if not p.tp_done and multiple >= 1 + rules.take_profit_pct / 100:
        return rules.take_profit_fraction, "take-profit"
    if peak >= 1 + rules.trail_pct / 100 and multiple <= peak * (1 - rules.trail_pct / 100):
        return 1.0, "trailing-stop"
    if now - p.opened >= rules.max_hold_min * 60:
        return 1.0, "time-limit"
    return 0.0, ""
