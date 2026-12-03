"""Weekly review of your real MT5 trades: what the losers and winners did, and how your own closes compare
with leaving the trade to its stop and target. Read-only. Used by the weekly report and /learn.

Your closes are scored against the plan: after each trade you closed yourself, the next 24 hours of 1-minute
prices show whether the stop or the target would have come first. Once there are 100 of them, the running
total says whether your timing adds money; only then is it worth turning into a rule (and testing that on
2019-2026 prices first, as on 3 Dec 2026, when the habit as a fixed rule lost).
"""
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from .timeutils import server_to_utc

def usd(x: float) -> str:
    return f"{'+' if x >= 0 else '−'}${abs(x):,.0f}"


BY = {0: "you", 1: "you", 2: "you", 3: "bot", 4: "stop loss", 5: "take profit", 6: "stop out"}


def closed_trades(mt5, since: datetime, server_time: str) -> pd.DataFrame:
    """One row per closed position since `since`: who closed it, profit, result and best/worst move in x risk."""
    now = datetime.now(timezone.utc) + timedelta(days=1)
    deals = pd.DataFrame([d._asdict() for d in mt5.history_deals_get(since, now) or ()])
    orders = pd.DataFrame([o._asdict() for o in mt5.history_orders_get(since, now) or ()])
    if deals.empty:
        return pd.DataFrame()
    deals = deals[deals.symbol.fillna("") != ""]
    rows = []
    for pid, g in deals.groupby("position_id"):
        g = g.sort_values("time_msc")
        ins, outs = g[g.entry == 0], g[g.entry.isin([1, 3])]
        if ins.empty or outs.empty:
            continue
        i0 = ins.iloc[0]
        sgn = 1 if i0.type == 0 else -1
        oo = orders[orders.position_id == pid] if not orders.empty else orders
        sl = next((x for x in oo.sl if x), 0.0) if not oo.empty else 0.0
        tp = next((x for x in oo.tp if x), 0.0) if not oo.empty else 0.0
        if not sl:
            continue                                   # no stop: no way to measure risk
        entry, risk = i0.price, abs(i0.price - sl)
        exitp = (outs.price * outs.volume).sum() / outs.volume.sum()
        t_in, t_out = int(i0.time), int(outs.time.max())
        r = mt5.copy_rates_range(i0.symbol, mt5.TIMEFRAME_M1, datetime.fromtimestamp(t_in, timezone.utc),
                                 datetime.fromtimestamp(t_out + 60, timezone.utc))
        best = worst = np.nan
        if r is not None and len(r):
            best = ((r["high"].max() - entry) if sgn > 0 else (entry - r["low"].min())) / risk
            worst = ((entry - r["low"].min()) if sgn > 0 else (r["high"].max() - entry)) / risk
        rows.append(dict(ticket=pid, symbol=i0.symbol, sgn=sgn, entry=entry, sl=sl, tp=tp,
                         closed=server_to_utc(pd.DatetimeIndex([pd.to_datetime(t_out, unit="s")]), server_time)[0],
                         t_out=t_out, by=BY.get(int(outs.iloc[-1].reason), "other"),
                         bot=str(i0.comment).startswith("fxbot"),
                         profit=float(g.profit.sum() + g.commission.sum() + g.swap.sum() + g.fee.sum()),
                         r=sgn * (exitp - entry) / risk, best=best, worst=worst))
    return pd.DataFrame(rows)


def if_left(mt5, t) -> str | None:
    """For a trade you closed: would its stop or its target have come first in the next 24 hours?"""
    r = mt5.copy_rates_range(t.symbol, mt5.TIMEFRAME_M1, datetime.fromtimestamp(t.t_out, timezone.utc),
                             datetime.fromtimestamp(t.t_out + 86400, timezone.utc))
    for x in r if r is not None else ():
        if (x["low"] <= t.sl) if t.sgn > 0 else (x["high"] >= t.sl):
            return "stop"
        if t.tp and ((x["high"] >= t.tp) if t.sgn > 0 else (x["low"] <= t.tp)):
            return "target"
    return None


def lines(mt5, df: pd.DataFrame, days: int = 30) -> list[str]:
    if df.empty:
        return ["🧠 <b>Lessons from your trades</b>: no closed trades with a stop loss yet."]
    recent = df[df.closed >= pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=days)]
    out = [f"🧠 <b>Lessons from your trades</b> (last {days} days, {len(recent)} closed)"]
    sl = recent[recent.by == "stop loss"]
    if len(sl):
        up = int((sl.best >= 0.5).sum())
        out.append(f"• Stopped out: {len(sl)} ({usd(sl.profit.sum())}). On average they were up "
                   f"{sl.best.mean():+.1f}x risk first; {up} reached +0.5x before turning.")
    tp = recent[recent.by == "take profit"]
    if len(tp):
        out.append(f"• Target hit: {len(tp)} ({usd(tp.profit.sum())}).")
    you = df[df.by == "you"].copy()
    if len(you):
        you["left"] = [if_left(mt5, t) for t in you.itertuples()]
        risk_usd = (you.profit / you.r.replace(0, np.nan)).abs()
        tgt_r = ((you.tp - you.entry).abs() / (you.entry - you.sl).abs()).where(you.tp > 0)
        plan_r = np.where(you.left == "stop", -1.0, np.where(you.left == "target", tgt_r, np.nan))
        plan_usd = plan_r * risk_usd
        done = ~np.isnan(plan_usd)
        r30 = you[you.closed >= pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=days)]
        out.append(f"• You closed {len(r30)} yourself this month ({usd(r30.profit.sum())}).")
        out.append(f"• <b>Your timing vs the plan</b>, all {len(you)} you closed since tracking began: you made "
                   f"{usd(you.profit.sum())}; left alone, the ones that reached their stop or target would have "
                   f"made {usd(np.nansum(plan_usd))} ({int((you.left == 'stop').sum())} would have hit the stop, "
                   f"{int((you.left == 'target').sum())} the target).")
        need = max(0, 100 - int(done.sum()))
        out.append(f"  <i>{'Enough trades to judge: I will test your timing as a rule.' if need == 0 else f'{need} more of your closes needed before this means much.'}</i>")
    return out
