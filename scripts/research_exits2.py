"""Research 2026-12-03 (2): breakeven, trailing-stop and time exits, and the user's own closing habit as rules.

Same signals, costs and pass rule as research_exits.py (the three live intraday feeds, 2019-2026,
Elev8 prices, 5-minute candles, stop first when both are hit in one candle, every trade risks 1% at
its own stop, so results are in "x risk").

Rules fixed BEFORE running:
  * baseline: the feeds' current plan (half at 1x, half at 2x the stop, stop to entry after the first).
  * breakeven: stop to entry once the trade is up 0.3 / 0.5 / 0.75 x risk (targets as the plan).
  * trailing: once up 0.3 / 0.5 / 1.0 x risk, the stop follows the best price at 0.3 / 0.5 / 1.0 x risk
    behind it, no fixed target (only the feed's time limit).
  * time: close after 1 / 2 / 4 hours (original stop, no target).
  * the user's habit, measured on their 28 early closes of bot trades (MT5, 27 Nov - 2 Dec 2026):
    winners closed at a median +0.21 x risk after reaching +0.47; losers cut at about -0.6:
      U1 take profit +0.2, cut at -0.6
      U2 cut at -0.6; once up +0.45, lock in +0.2 (stop moves to +0.2), no target
      U3 = U2 but keeping the plan's targets
      U4 = U1 and close after 2 hours
  * PASS: all-years t >= 3 (clustered by day), 2019-23 and 2024-26 both > 0, positive at double costs.
Usage:  .venv\\Scripts\\python scripts\\research_exits2.py
"""
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

from forexbot.config import load_config
from forexbot.data import load_bars
from forexbot.engine import _try_fill
from forexbot.instruments import load_costs, load_specs
from forexbot.signals import Source
from forexbot.strategies import get_strategy

sys.stdout.reconfigure(encoding="utf-8")
FEEDS = ["x_crypto_breakout", "x_crypto_pullback", "x_fx_ny_range"]
SPLIT = pd.Timestamp("2024-01-01", tz="UTC")
H = 3_600_000_000_000          # one hour in ns

# name: dict(stop=k, targets=[(R, fraction)], be=trigger, lock=(trigger, level), trail=(trigger, distance), hours=N)
PLAN = [(1.0, 0.5), (2.0, 0.5)]
RULES = {"plan (now)": dict(targets=PLAN, be_after_tp1=True)}
for a in (0.3, 0.5, 0.75):
    RULES[f"breakeven at +{a}"] = dict(targets=PLAN, be_after_tp1=True, be=a)
for act in (0.3, 0.5, 1.0):
    for dist in (0.3, 0.5, 1.0):
        RULES[f"trail {dist} after +{act}"] = dict(trail=(act, dist))
for h in (1, 2, 4):
    RULES[f"close after {h}h"] = dict(hours=h)
RULES["U1 your timing: +0.2 / -0.6"] = dict(stop=0.6, targets=[(0.2 / 0.6, 1.0)])
RULES["U2 your lock-in"] = dict(stop=0.6, lock=(0.45 / 0.6, 0.2 / 0.6))
RULES["U3 lock-in + plan targets"] = dict(stop=0.6, lock=(0.45 / 0.6, 0.2 / 0.6), targets=[(1 / 0.6, 0.5), (2 / 0.6, 0.5)], be_after_tp1=True)
RULES["U4 your timing + 2h limit"] = dict(stop=0.6, targets=[(0.2 / 0.6, 1.0)], hours=2)


def run(sig, t, o, h, l, c, sp, slip, rule):
    """R (in units of the trade's own stop) or None if never filled. Mirrors engine.simulate."""
    buy = sig.side == "buy"
    sgn = 1 if buy else -1
    i = int(np.searchsorted(t, sig.created.value))
    expires = sig.expires.value if sig.expires is not None else None
    n = len(t)
    risk = abs(sig.entry - sig.sl) * rule.get("stop", 1.0)
    entry = sig.entry                                  # levels are set from the signal's price, as in MT5
    sl = entry - sgn * risk
    targets = [(entry + sgn * r * risk, f) for r, f in rule.get("targets", [])]
    first_tp = targets[0][0] if targets else None
    while i < n:
        if expires is not None and t[i] >= expires:
            return None
        fill = _try_fill(sig, o[i], h[i], l[i], sp, slip)
        if fill is not None:
            break
        if sig.cancel_if_tp_before_fill and first_tp is not None and ((h[i] >= first_tp) if buy else (l[i] + sp <= first_tp)):
            return None                                # price ran to the target without us
        i += 1
    else:
        return None
    end = sig.close_by.value if sig.close_by is not None else None
    if rule.get("hours"):
        cap = t[i] + rule["hours"] * H
        end = cap if end is None else min(end, cap)
    left, gain, best = 1.0, 0.0, entry
    tp_done = 0

    def out(px, frac):
        nonlocal left, gain
        gain += frac * sgn * (px - fill)
        left -= frac

    # fill candle: only the stop
    if (l[i] <= sl) if buy else (h[i] + sp >= sl):
        out((min(sl, fill - sp) - slip) if buy else (max(sl, fill + sp) + slip), 1.0)
        return gain / risk
    i += 1
    while i < n and left > 1e-9:
        if end is not None and t[i] >= end:
            out(o[i] if buy else o[i] + sp, left)
            break
        if (l[i] <= sl) if buy else (h[i] + sp >= sl):
            out((min(sl, o[i]) - slip) if buy else (max(sl, o[i] + sp) + slip), left)
            break
        if tp_done < len(targets):                      # one target per candle, as the engine does
            px, frac = targets[tp_done]
            if (h[i] >= px) if buy else (l[i] + sp <= px):
                out(max(px, o[i]) if buy else min(px, o[i] + sp), left if tp_done == len(targets) - 1 else min(frac, left))
                tp_done += 1
                if rule.get("be_after_tp1") and sgn * (sl - fill) < 0:
                    sl = fill
        if left <= 1e-9:
            break
        best = max(best, h[i]) if buy else min(best, l[i])
        up = sgn * (best - entry) / risk
        if rule.get("be") is not None and up >= rule["be"] and sgn * (sl - entry) < 0:
            sl = entry
        if rule.get("lock") and up >= rule["lock"][0]:
            lv = entry + sgn * rule["lock"][1] * risk
            if sgn * (lv - sl) > 0:
                sl = lv
        if rule.get("trail") and up >= rule["trail"][0]:
            lv = best - sgn * rule["trail"][1] * risk
            if sgn * (lv - sl) > 0:
                sl = lv
        i += 1
    else:
        if left > 1e-9:
            out(c[n - 1] if buy else c[n - 1] + sp, left)
    return gain / risk


def job(args):
    name, sym = args
    cfg = load_config()
    specs = load_specs()
    src = next(Source(**s) for s in cfg["signals"] if s["name"] == name)
    params = {**cfg["strategies"][src.strategy], **src.params}
    bars = load_bars(sym, params["timeframe"])
    bars = bars[~bars.index.duplicated()]
    ex = load_bars(sym, "M5")
    ex = ex[~ex.index.duplicated()]
    arrs = (ex.index.as_unit("ns").asi8, *(ex[k].to_numpy(float) for k in ("open", "high", "low", "close")))
    cost = load_costs(cfg, sym)
    sigs = [s for s in get_strategy(src.strategy).generate(bars, sym, params, specs[sym])
            if s.created >= pd.Timestamp("2019-01-01", tz="UTC") and s.created.value < arrs[0][-1]]
    rows = []
    for rname, rule in RULES.items():
        for mult in (1, 2):
            first = {}
            for s in sigs:
                c = cost.at_price(s.entry)
                r = run(s, *arrs, mult * c.spread, mult * c.slippage, rule)
                if r is None:
                    continue
                g = s.oco_group or id(s)
                if g not in first:                     # the other side of a pair can't also trade
                    first[g] = (s.created, r)
            rows += [(name, sym, rname, mult, cr, r) for cr, r in first.values()]
    return rows


def tstat(r, day):
    m = r.mean()
    s = pd.Series(r - m).groupby(day).sum().to_numpy()
    se = np.sqrt((s ** 2).sum()) / len(r)
    return m / se if se else 0.0


def main():
    cfg = load_config()
    jobs = [(s["name"], sym) for s in cfg["signals"] if s["name"] in FEEDS for sym in s["symbols"]]
    rows = []
    with ProcessPoolExecutor(len(jobs)) as pool:
        for r in pool.map(job, jobs):
            rows += r
    d = pd.DataFrame(rows, columns=["feed", "sym", "rule", "costs", "created", "r"])
    d["day"] = d.created.dt.floor("D")
    out = []
    for (feed, rule), g in d.groupby(["feed", "rule"], sort=False):
        a, b = g[g.costs == 1], g[g.costs == 2]
        ins, oos = a[a.created < SPLIT].r, a[a.created >= SPLIT].r
        t = tstat(a.r.to_numpy(), a.day.to_numpy())
        ok = t >= 3 and ins.mean() > 0 and oos.mean() > 0 and b.r.mean() > 0
        out.append(dict(feed=feed, rule=rule, trades=len(a), win=(a.r > 0).mean(), avg=a.r.mean(), y19_23=ins.mean(),
                        y24_26=oos.mean(), t=t, x2=b.r.mean(), verdict="PASS" if ok else "fail"))
    o = pd.DataFrame(out)
    pd.set_option("display.width", 220)
    pd.set_option("display.max_rows", 200)
    print(o.round(3).to_string())
    o.to_csv("reports/research_exits2_2026-12-03.csv", index=False)
    print(f"\nPASS: {int((o.verdict == 'PASS').sum())} of {len(o)}. Positive on average: {int((o.avg > 0).sum())}.")
    best = o.loc[o.groupby("feed").avg.idxmax()]
    print("\nBest rule per feed:\n" + best[["feed", "rule", "avg", "win", "t"]].round(3).to_string())


if __name__ == "__main__":
    main()
