"""Research 2026-12-03 (user's idea): smaller stops with bigger lots, and/or smaller take profits.

The user saw trades go into profit and then come back to the stop. Question: would a tighter stop
(same 1% risk, so bigger lots) or a closer target have made the live feeds profitable?

Fixed before running:
  * Feeds: the three live intraday feeds (x_crypto_breakout, x_crypto_pullback, x_fx_ny_range), their
    exact signals 2019-2026 on Elev8 prices, same entries.
  * Stop: 1, 0.75, 0.5 or 0.33 x the feed's stop distance. Lots grow so every trade still risks 1%,
    so results are in "x risk" (1.0 = +1% of the account).
  * Target: one take profit at 0.3, 0.5, 0.75, 1, 1.5 or 2 x the (new) stop, or the current plan
    (half at 1x, half at 2x, stop to entry after the first).
  * Elev8 spread + slippage, stop first if both are hit in the same candle, the feed's time limit.
  * PASS: all-years t >= 3 (clustered by day), 2019-23 and 2024-26 both > 0, positive at double costs.
Usage:  .venv\\Scripts\\python scripts\\research_exits.py
"""
import sys
from dataclasses import replace

import numpy as np
import pandas as pd

from forexbot.config import load_config
from forexbot.data import load_bars
from forexbot.engine import Bars, simulate
from forexbot.instruments import load_costs, load_specs
from forexbot.signals import Source
from forexbot.strategies import get_strategy

sys.stdout.reconfigure(encoding="utf-8")
FEEDS = ["x_crypto_breakout", "x_crypto_pullback", "x_fx_ny_range"]
STOPS = (1.0, 0.75, 0.5, 0.33)
TARGETS = ("plan", 0.3, 0.5, 0.75, 1.0, 1.5, 2.0)
SPLIT = pd.Timestamp("2024-01-01", tz="UTC")


def variant(s, k, j):
    sign = 1 if s.side == "buy" else -1
    risk = abs(s.entry - s.sl) * k
    sl = s.entry - sign * risk
    if j == "plan":
        return replace(s, sl=sl, tp1=s.entry + sign * risk, tp2=s.entry + sign * 2 * risk, tp1_close_pct=50.0,
                       move_sl_to_be=True, trail_distance=None)
    return replace(s, sl=sl, tp1=s.entry + sign * j * risk, tp2=None, tp1_close_pct=100.0, trail_distance=None)


def tstat(r, day):
    m = r.mean()
    s = pd.Series(r - m).groupby(day).sum().to_numpy()
    se = np.sqrt((s ** 2).sum()) / len(r)
    return m / se if se else 0.0


def main():
    cfg = load_config()
    specs = load_specs()
    feeds = {s["name"]: Source(**s) for s in cfg["signals"]}
    rows = []
    for name in FEEDS:
        src = feeds[name]
        params = {**cfg["strategies"][src.strategy], **src.params}
        mod = get_strategy(src.strategy)
        exec_tf = params.get("execution_timeframe") or cfg["backtest"].get("execution_timeframe") or params["timeframe"]
        for sym in src.symbols:
            bars = load_bars(sym, params["timeframe"])
            bars = bars[~bars.index.duplicated()]
            ex = load_bars(sym, exec_tf)
            ex = Bars.from_df(ex[~ex.index.duplicated()])
            cost = load_costs(cfg, sym)
            sigs = [s for s in mod.generate(bars, sym, params, specs[sym]) if s.created >= pd.Timestamp("2019-01-01", tz="UTC")]
            for k in STOPS:
                for j in TARGETS:
                    done = {}
                    for s in sigs:
                        v = variant(s, k, j)
                        for mult in (1, 2):
                            c = cost.at_price(v.entry)
                            if mult == 2:
                                c = type(c)(spread=2 * c.spread, slippage=2 * c.slippage, commission_per_lot=c.commission_per_lot)
                            res = simulate(v, ex, c)
                            if not res.filled:
                                continue
                            g = s.oco_group or id(s)
                            key = (g, mult)
                            if key in done and done[key][0] <= res.fill_time:
                                continue               # the other side of the pair filled first
                            done[key] = (res.fill_time, res.r_multiple, s.created)
                    for (g, mult), (ft, r, created) in done.items():
                        rows.append((name, sym, k, str(j), mult, created, r))
            print(f"{name} {sym}: {len(sigs)} signals", flush=True)
    d = pd.DataFrame(rows, columns=["feed", "sym", "stop", "target", "costs", "created", "r"])
    d["day"] = d.created.dt.floor("D")
    out = []
    for (feed, k, j), g in d.groupby(["feed", "stop", "target"], sort=False):
        a, b = g[g.costs == 1], g[g.costs == 2]
        ins, oos = a[a.created < SPLIT].r, a[a.created >= SPLIT].r
        t = tstat(a.r.to_numpy(), a.day.to_numpy())
        ok = t >= 3 and ins.mean() > 0 and oos.mean() > 0 and b.r.mean() > 0
        out.append(dict(feed=feed, stop=k, target=j, trades=len(a), win=(a.r > 0).mean(), avg=a.r.mean(),
                        y19_23=ins.mean(), y24_26=oos.mean(), t=t, x2=b.r.mean(), per_month=a.r.sum() / 95,
                        verdict="PASS" if ok else "fail"))
    o = pd.DataFrame(out)
    pd.set_option("display.width", 220)
    pd.set_option("display.max_rows", 200)
    print(o.round(3).to_string())
    o.to_csv("reports/research_exits_2026-12-03.csv", index=False)
    print(f"\nPASS: {int((o.verdict == 'PASS').sum())} of {len(o)}. Positive on average: {int((o.avg > 0).sum())}.")


if __name__ == "__main__":
    main()
