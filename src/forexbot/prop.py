"""Prop-firm rules (FTMO-style 2-step challenge) as limits the bot obeys before placing any trade.

A challenge is failed the moment equity breaks either limit, even for a second, so the bot checks the
worst case: if every open trade, every pending order and the new trade all hit their stops right now,
would equity still be above both lines (with a safety buffer)? If not, the new trade is made smaller
or not placed.

  * Daily loss: equity may not fall more than daily_loss_pct of the INITIAL balance below the balance
    at the start of the day (FTMO: midnight Prague time, CE(S)T).
  * Maximum loss: equity may never go below initial balance x (1 - max_loss_pct).
  * Targets: step 1 +10%, step 2 +5% of the initial balance (each step starts again from the initial
    balance on a new account).
On the demo account the same rules run as a "practice challenge" from the day they were switched on.
"""
from dataclasses import dataclass

import pandas as pd

FIRM_TZ = "Europe/Prague"


@dataclass
class Limits:
    initial: float
    daily_loss_pct: float = 5.0
    max_loss_pct: float = 10.0
    buffer_pct: float = 1.0          # stay this far (in % of the initial balance) away from each line

    def room(self, equity: float, day_start: float, open_risk: float) -> tuple[float, str]:
        """Money the next trade may risk, and which limit is the tighter one."""
        daily_floor = day_start - (self.daily_loss_pct - self.buffer_pct) / 100 * self.initial
        total_floor = self.initial * (1 - (self.max_loss_pct - self.buffer_pct) / 100)
        daily, total = equity - open_risk - daily_floor, equity - open_risk - total_floor
        return (daily, "daily loss limit") if daily < total else (total, "maximum loss limit")


def day_key(now: pd.Timestamp) -> str:
    return str(now.tz_convert(FIRM_TZ).date())


def progress_lines(initial: float, balance: float, equity: float, worst_day_pct: float, lowest: float,
                   started: str, step: int, targets: list[float], limits: Limits) -> list[str]:
    target = targets[min(step, len(targets)) - 1]
    gain = (balance / initial - 1) * 100
    bar = max(0, min(10, round(gain / target * 10))) if target else 0
    return ["", f"🏁 <b>Practice prop challenge</b> (FTMO-style rules, since {pd.Timestamp(started):%d %b})",
            f"• Step {step}: {gain:+.2f}% of the +{target:g}% target  [{'█' * bar}{'░' * (10 - bar)}]",
            f"• Worst day so far: {worst_day_pct:.2f}% (limit −{limits.daily_loss_pct:g}%) · lowest point: "
            f"{(lowest / initial - 1) * 100:+.2f}% (limit −{limits.max_loss_pct:g}%)",
            f"• Equity now ${equity:,.2f} · the bot keeps a {limits.buffer_pct:g}% safety gap from both limits."]
