"""Research 2026-12-03 (3): more trend signals on the markets where the trend rule works.

User's question: can we get more of the slower trend signals, e.g. smaller surges with bigger lots?
Fixed BEFORE running:
  * Markets: the two live trend groups, tested separately: crypto (BTC, ETH, XRP) and metals & oil
    (gold, silver, Brent, WTI). No other markets (they failed on 19-20 Nov).
  * Grid: chart daily or 4-hour; breakout of the last 10 / 20 / 30 / 55 candles; stop 1.5 / 2 / 3 x ATR
    (smaller stop = bigger lots, same 1% risk); trailing stop 2 / 3 / 5 x ATR. 72 settings per group.
    The live setting is daily, 55, 3, 5.
  * One open trade per market at a time (as live), Elev8 costs, replayed on hourly candles.
  * What counts is TOTAL profit per year at 1% risk (more trades only help if the total rises).
  * PASS: t >= 3 clustered by day, 2019-23 > 0, 2024-26 > 0 and >= half of 2019-23 with >= 30 trades,
    positive at double costs, AND more profit per year than the live setting.
    With 144 settings, a few will look good by luck: a winner must also have most of its neighbours
    (one step away in the grid) positive.
Usage:  .venv\\Scripts\\python scripts\\research_trend_more.py
"""
import copy
import itertools
import shutil
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

from forexbot import DATA_DIR, REPORTS_DIR
from forexbot.backtest import run_backtest
from forexbot.config import load_config
from forexbot.data import load_bars, save_bars
from forexbot.instruments import SPECS_FILE

sys.stdout.reconfigure(encoding="utf-8")
GROUPS = {"Crypto": ["BTCUSD", "ETHUSD", "XRPUSD"], "Metals & oil": ["XAUUSD", "XAGUSD", "XBRUSD", "XTIUSD"]}
TFS, DAYS, SLS, TRAILS = ("D1", "H4"), (10, 20, 30, 55), (1.5, 2.0, 3.0), (2.0, 3.0, 5.0)
WORK = DATA_DIR / "trend_more"
YEARS = (pd.Timestamp.now() - pd.Timestamp("2019-01-01")).days / 365.25


def prepare():
    """A data folder with daily, hourly and 4-hour (Elev8 server clock) candles."""
    WORK.mkdir(exist_ok=True)
    shutil.copy(DATA_DIR / SPECS_FILE, WORK / SPECS_FILE)
    for s in sum(GROUPS.values(), []):
        h1 = load_bars(s, "H1")
        h1 = h1[~h1.index.duplicated()]
        save_bars(h1, s, "H1", WORK)
        d1 = load_bars(s, "D1")
        save_bars(d1[~d1.index.duplicated()], s, "D1", WORK)
        loc = h1.index.tz_convert("Europe/Athens").tz_localize(None).floor("4h")
        g = h1.groupby(loc)
        h4 = g.agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"))
        h4.index = h4.index.tz_localize("Europe/Athens", ambiguous=True, nonexistent="shift_forward").tz_convert("UTC")
        save_bars(h4[~h4.index.duplicated()], s, "H4", WORK)


def one(args):
    group, tf, days, sl, trail = args
    cfg = load_config()
    cfg["risk"].update(max_open_trades=10_000, daily_loss_limit_pct=10_000)
    dear = copy.deepcopy(cfg)
    for s, c in dear["costs"].items():
        dear["costs"][s] = {k: (v * 2 if k != "commission_per_lot" else v) for k, v in c.items()}
    p = {"timeframe": tf, "entry_days": days, "sl_atr": sl, "trail_atr": trail, "execution_timeframe": "H1"}
    syms = GROUPS[group]
    out = {}
    for name, c in (("r", cfg), ("x2", dear)):
        out[name] = pd.concat([run_backtest(c, "daily_trend", syms, o, p, WORK).trades for o in (False, True)])
    return args, out


def tstat(r, day):
    m = r.mean()
    s = pd.Series(r - m).groupby(day).sum().to_numpy()
    se = np.sqrt((s ** 2).sum()) / len(r)
    return m / se if se else 0.0


def main():
    prepare()
    grid = list(itertools.product(GROUPS, TFS, DAYS, SLS, TRAILS))
    rows = []
    with ProcessPoolExecutor(12) as pool:
        for (group, tf, days, sl, trail), out in pool.map(one, grid):
            t, x2 = out["r"], out["x2"]
            if t.empty:
                continue
            created = pd.to_datetime(t.created, utc=True)
            ins, oos = t[created < "2024-01-01"].r, t[created >= "2024-01-01"].r
            rows.append(dict(group=group, tf=tf, days=days, sl=sl, trail=trail, trades_yr=len(t) / YEARS,
                             win=(t.r > 0).mean(), avg=t.r.mean(), r_per_year=t.r.sum() / YEARS,
                             y19_23=ins.mean(), y24_26=oos.mean(), n_oos=len(oos),
                             t=tstat(t.r.to_numpy(), created.dt.floor("D").to_numpy()), x2=x2.r.mean()))
            print(f"{group} {tf} {days} {sl} {trail}: {len(t)} trades", flush=True)
    d = pd.DataFrame(rows)
    live = d[(d.tf == "D1") & (d.days == 55) & (d.sl == 3.0) & (d.trail == 5.0)].set_index("group").r_per_year
    d["live_r_yr"] = d.group.map(live)
    ok = ((d.t >= 3) & (d.y19_23 > 0) & (d.y24_26 > 0) & (d.y24_26 >= 0.5 * d.y19_23) & (d.n_oos >= 30)
          & (d.x2 > 0) & (d.r_per_year > d.live_r_yr))

    def neighbours_positive(r):
        near = d[(d.group == r.group) & (d.tf == r.tf)
                 & (((d.days != r.days).astype(int) + (d.sl != r.sl).astype(int) + (d.trail != r.trail).astype(int)) == 1)]
        near = near[(near.days.map(DAYS.index) - DAYS.index(r.days)).abs().le(1)
                    & (near.sl.map(SLS.index) - SLS.index(r.sl)).abs().le(1)
                    & (near.trail.map(TRAILS.index) - TRAILS.index(r.trail)).abs().le(1)]
        return (near.avg > 0).mean() if len(near) else 0.0
    d["neighbours_pos"] = d.apply(neighbours_positive, axis=1)
    d["verdict"] = np.where(ok & (d.neighbours_pos >= 0.6), "PASS", np.where(ok, "lucky?", "fail"))
    pd.set_option("display.width", 230)
    pd.set_option("display.max_rows", 300)
    cols = ["group", "tf", "days", "sl", "trail", "trades_yr", "win", "avg", "r_per_year", "y19_23", "y24_26", "t", "x2",
            "neighbours_pos", "verdict"]
    print(d.sort_values(["group", "r_per_year"], ascending=[True, False])[cols].round(3).to_string())
    d.to_csv(REPORTS_DIR / "research_trend_more_2026-12-03.csv", index=False)
    print("\nLive setting (daily, 55, 3, 5):\n" + d[d.index.isin(d[(d.tf == "D1") & (d.days == 55) & (d.sl == 3) & (d.trail == 5)].index)][cols].round(3).to_string())
    print(f"\nPASS {int((d.verdict == 'PASS').sum())}, lucky? {int((d.verdict == 'lucky?').sum())}, of {len(d)}")


if __name__ == "__main__":
    main()
