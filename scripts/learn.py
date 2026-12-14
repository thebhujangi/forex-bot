"""Monthly learning check (see forexbot/learning.py for how and why).

For every signal feed: replay all its signals since 2019 on Elev8 prices, then a walk-forward test decides
whether a learned filter improves it on years the model never saw. Writes state/learned.json; the running
bot picks it up and messages you what changed.

Usage:  .venv\\Scripts\\python scripts\\learn.py [--download]
        --download first refreshes the price history from MT5 (MT5 must be open and logged in)
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from forexbot import DATA_DIR, STATE_DIR
from forexbot import learning as ln
from forexbot.config import load_config
from forexbot.data import load_bars
from forexbot.engine import Bars, simulate
from forexbot.instruments import load_costs, load_specs
from forexbot.signals import Source
from forexbot.strategies import get_strategy
from forexbot.timeutils import TIMEFRAME_MINUTES

sys.stdout.reconfigure(encoding="utf-8")
OUT = STATE_DIR / "learned.json"
TEST_YEARS = [2022, 2023, 2024, 2025, 2026]
START = pd.Timestamp("2019-01-01", tz="UTC")


def bars_for(sym: str, tf: str) -> pd.DataFrame:
    if tf == "H4" and not (DATA_DIR / f"{sym}_H4.csv.gz").exists():
        h1 = load_bars(sym, "H1")
        h1 = h1[~h1.index.duplicated()]
        loc = h1.index.tz_convert("Europe/Athens").tz_localize(None).floor("4h")
        g = h1.groupby(loc)
        b = g.agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"))
        b.index = b.index.tz_localize("Europe/Athens", ambiguous=True, nonexistent="shift_forward").tz_convert("UTC")
    else:
        b = load_bars(sym, tf)
    return b[~b.index.duplicated()]


def feed_trades(cfg, specs, src: Source, btc: pd.Series) -> pd.DataFrame:
    """Every trade the feed would have made: one at a time per market, the first side of a pair to fill."""
    params = {**cfg["strategies"][src.strategy], **src.params}
    tf = params["timeframe"]
    ex_tf = params.get("execution_timeframe") or cfg["backtest"].get("execution_timeframe") or tf
    step = pd.Timedelta(minutes=TIMEFRAME_MINUTES[tf])
    out = []
    for sym in src.symbols:
        try:
            bars, ex = bars_for(sym, tf), bars_for(sym, ex_tf)
        except FileNotFoundError as e:
            print(f"  {src.name} {sym}: no data ({e})", flush=True)
            continue
        cost, eb = load_costs(cfg, sym), Bars.from_df(ex)
        sigs = [s for s in get_strategy(src.strategy).generate(bars, sym, params, specs[sym]) if s.created >= START]
        groups: dict = {}
        for s in sigs:
            groups.setdefault(s.oco_group or id(s), []).append(s)
        busy, rows = pd.Timestamp.min.tz_localize("UTC"), []
        for g in sorted(groups.values(), key=lambda v: v[0].created):
            if g[0].created < busy:
                continue
            best = None
            for s in g:
                res = simulate(s, eb, cost.at_price(s.entry))
                if res.filled and (best is None or res.fill_time < best[1].fill_time):
                    best = (s, res)
            if best is None:
                continue
            s, res = best
            busy = res.exit_time
            rows.append((s.created, 1 if s.side == "buy" else -1, res.r_multiple))
        if not rows:
            continue
        created = pd.DatetimeIndex([r[0] for r in rows])
        idx = bars.index.get_indexer(created - step)
        ok = idx >= 0
        f = ln.features(bars, idx[ok], np.array([r[1] for r in rows])[ok], created[ok], btc)
        f["r"], f["created"], f["symbol"] = np.array([r[2] for r in rows])[ok], created[ok], sym
        out.append(f)
        print(f"  {src.name} {sym}: {ok.sum()} trades", flush=True)
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame()


def tstat(x, day):
    m = x.mean()
    s = pd.Series(x - m).groupby(day).sum().to_numpy()
    se = np.sqrt((s ** 2).sum()) / len(x)
    return m / se if se else 0.0


def judge(df: pd.DataFrame, symbols: list[str]) -> dict:
    """Walk-forward test; returns the verdict and, if it helps, a model fitted on all years."""
    df = df.sort_values("created").reset_index(drop=True)
    X, y = ln.design(df, symbols), (df.r > 0).astype(int).to_numpy()
    year = df.created.dt.year.to_numpy()
    kept = np.zeros(len(df), bool)
    tested = np.isin(year, TEST_YEARS)
    years = []
    for Y in TEST_YEARS:
        tr, te = year < Y, year == Y
        if te.sum() < 10 or tr.sum() < 100:
            continue
        m = ln.Model(ln.fit(X[tr], y[tr]))
        keep = np.array([m.score(row) >= m.cut for row in X[te].to_dict("records")])
        kept[np.flatnonzero(te)[keep]] = True
        r = df.r.to_numpy()[te]
        years.append({"year": int(Y), "all": float(r.mean()), "kept": float(r[keep].mean()) if keep.any() else None})
    r = df.r.to_numpy()
    if not tested.any() or not years:
        return {"enabled": False, "why": "not enough history", "trades": int(len(df))}
    span = max(0.25, (df.created[tested].max() - df.created[tested].min()).days / 365.25)
    diff = np.where(kept[tested], r[tested], 0) * 2 - r[tested]
    t = tstat(diff, df.created[tested].dt.floor("D").to_numpy())
    every = all(v["kept"] is not None and v["kept"] >= v["all"] - 1e-9 for v in years)
    a, k = float(r[tested].mean()), float(r[kept].mean()) if kept.any() else float("nan")
    ry_a, ry_k = float(r[tested].sum() / span), float(r[kept].sum() / span)
    helps = bool(k > a and t >= 2 and every and ry_k >= ry_a)
    out = {"enabled": helps, "trades": int(len(df)), "test_all": a, "test_kept": k, "t": float(t), "every_year": every,
           "r_per_year_all": ry_a, "r_per_year_kept": ry_k, "years": years}
    final = ln.fit(X, y)
    m = ln.Model(final)
    w = pd.Series(final["coef"], index=final["columns"])
    w = w[[c for c in w.index if c in ln.PLAIN]].sort_values()
    out["learned"] = {"helps": [ln.PLAIN[c] for c in w.index[::-1][:3] if w[c] > 0],
                      "hurts": [ln.PLAIN[c] for c in w.index[:3] if w[c] < 0]}
    if helps:
        out["model"] = final
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--download", action="store_true")
    args = ap.parse_args()
    cfg = load_config()
    feeds = [f for f in (Source(**s) for s in cfg["signals"]) if f.enabled]
    if args.download:
        syms = sorted({s for f in feeds for s in f.symbols})
        subprocess.run([sys.executable, str(Path(__file__).with_name("download_data.py")), "--symbols", *syms,
                        "--timeframes", "D1", "H1", "M15", "M5"], check=False)
    specs = load_specs()
    btc = ln.btc_trend(bars_for("BTCUSD", "D1"))
    old = ln.load(OUT).get("feeds", {})
    result = {"updated": pd.Timestamp.now(tz="UTC").isoformat(), "feeds": {}}
    for src in feeds:
        print(f"{src.name}:", flush=True)
        df = feed_trades(cfg, specs, src, btc)
        if df.empty:
            continue
        v = judge(df, src.symbols)
        v["was_enabled"] = bool(old.get(src.name, {}).get("enabled"))
        result["feeds"][src.name] = v
        print(f"  -> {'FILTER ON' if v['enabled'] else 'no filter'}: test {v.get('test_all', 0):+.3f}R all vs "
              f"{v.get('test_kept', 0):+.3f}R kept, t {v.get('t', 0):+.1f}, every year {v.get('every_year')}", flush=True)
    OUT.write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(f"Saved {OUT}")


if __name__ == "__main__":
    main()
