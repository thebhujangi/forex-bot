"""Research 2026-12-04: can the bot LEARN from its past wins and losses?

Idea ("meta-labelling"): keep each feed's entries, but let a model trained on past trades decide which
signals to send, from what the market looked like at the moment of the signal.

Fixed BEFORE running:
  * Trades: every 2019-2026 trade of the three tested trend feeds (crypto daily, crypto 4-hour, metals &
    oil daily) and the three experimental intraday feeds, on Elev8 prices with costs.
  * What the model sees at each signal (nothing from later): volatility and its regime, trend distance
    and slope, momentum, RSI, the signal candle's size and body, room to the 100-candle extreme, hour,
    weekday, US release (CPI/jobs/FOMC...) within 24 h before or after, chart patterns agreeing or
    disagreeing in the last 3 candles, Bitcoin's daily trend, side, market.
  * Models: logistic regression and gradient boosting, predicting "won" (result > 0).
  * Walk-forward: for each year 2022-2026, train only on the years before it, then keep the signals the
    model ranks in its top 50% (the cut-off is set on the training years). Nothing is tuned on test years.
  * LEARNING HELPS if, over the 2022-2026 test years together: the kept trades average more than all
    trades, the difference is significant (day-clustered t >= 2 on kept-minus-all), every one of the 5
    test years improves or ties, AND total profit per year is not lower (for the profitable feeds,
    skipping trades also skips winners).
Usage:  .venv\\Scripts\\python scripts\\research_learning.py
"""
import sys
import warnings

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
import research_trend_more as rt                                       # noqa: E402
from forexbot.backtest import run_backtest                              # noqa: E402
from forexbot.config import load_config                                 # noqa: E402
from forexbot.data import load_bars                                     # noqa: E402
from forexbot.engine import Bars, simulate                              # noqa: E402
from forexbot.instruments import load_costs, load_specs                 # noqa: E402
from forexbot.signals import Source                                     # noqa: E402
from forexbot.strategies import chart_patterns as cp, get_strategy      # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")
from sklearn.ensemble import HistGradientBoostingClassifier            # noqa: E402
from sklearn.linear_model import LogisticRegression                    # noqa: E402
from sklearn.pipeline import make_pipeline                              # noqa: E402
from sklearn.preprocessing import StandardScaler                        # noqa: E402

TEST_YEARS = [2022, 2023, 2024, 2025, 2026]
FOMC = __import__("research_news_impact").FOMC


def us_release_days() -> set:
    """Dates (UTC) of CPI, jobs, PPI, retail sales, GDP, PCE and FOMC releases, from FRED."""
    import research_news_impact as rn
    days = {pd.Timestamp(d, tz="UTC").normalize() for d in FOMC}
    for rid, _ in rn.RELEASES.values():
        try:
            days |= {pd.Timestamp(d, tz="UTC").normalize() for d in rn.fred_dates(rid)}
        except Exception:
            pass
    return days


def features(bars: pd.DataFrame, idx: np.ndarray, sides: np.ndarray, patterns: pd.DataFrame,
             btc_trend: pd.Series, news: set, created: pd.DatetimeIndex) -> pd.DataFrame:
    h, l, c, o = (bars[k] for k in ("high", "low", "close", "open"))
    pc = c.shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    atr, atr100 = tr.rolling(14).mean(), tr.rolling(100).mean()
    ema200, ema50 = c.ewm(span=200, adjust=False).mean(), c.ewm(span=50, adjust=False).mean()
    d = c.diff()
    rs = d.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean() / (-d.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rsi = 100 - 100 / (1 + rs)
    hi100, lo100 = h.rolling(100).max(), l.rolling(100).min()
    s = sides
    a = atr.to_numpy()[idx]
    f = pd.DataFrame({
        "atr_pct": a / c.to_numpy()[idx] * 100,
        "vol_regime": a / atr100.to_numpy()[idx],
        "trend": s * (c - ema200).to_numpy()[idx] / a,
        "slope": s * (ema50 - ema50.shift(10)).to_numpy()[idx] / a,
        "mom20": s * (c - c.shift(20)).to_numpy()[idx] / a,
        "rsi": np.where(s > 0, rsi.to_numpy()[idx], 100 - rsi.to_numpy()[idx]),
        "bar_range": (h - l).to_numpy()[idx] / a,
        "bar_body": s * (c - o).to_numpy()[idx] / a,
        "room": np.where(s > 0, (hi100 - c).to_numpy()[idx], (c - lo100).to_numpy()[idx]) / a,
        "hour_sin": np.sin(2 * np.pi * created.hour / 24), "hour_cos": np.cos(2 * np.pi * created.hour / 24),
        "weekday": created.weekday,
        "side": s,
        "btc_agree": s * btc_trend.reindex(created.normalize(), method="ffill").to_numpy(),
        "news": [int(any((t.normalize() + pd.Timedelta(days=k)) in news for k in (-1, 0, 1))) for t in created],
    })
    agree = np.zeros(len(idx))
    if len(patterns):
        for j, (i, sd) in enumerate(zip(idx, s)):
            near = patterns[(patterns.i <= i) & (patterns.i > i - 3)]
            agree[j] = ((near.side == ("buy" if sd > 0 else "sell")).sum() - (near.side != ("buy" if sd > 0 else "sell")).sum())
    f["patterns"] = agree
    return f


def trend_trades(cfg, specs, btc, news):
    out = []
    for g, tf, days, sl, trail in (("Crypto", "D1", 55, 3.0, 5.0), ("Crypto", "H4", 55, 2.0, 2.0),
                                   ("Metals & oil", "D1", 55, 3.0, 5.0)):
        p = {"timeframe": tf, "entry_days": days, "sl_atr": sl, "trail_atr": trail, "execution_timeframe": "H1"}
        t = pd.concat([run_backtest(cfg, "daily_trend", rt.GROUPS[g], o, p, rt.WORK).trades for o in (False, True)])
        step = pd.Timedelta(hours=4 if tf == "H4" else 24)
        for sym, gg in t.groupby("symbol"):
            bars = load_bars(sym, tf, rt.WORK)
            bars = bars[~bars.index.duplicated()]
            created = pd.DatetimeIndex(pd.to_datetime(gg.created, utc=True))
            idx = bars.index.get_indexer(created - step)
            ok = idx >= 0
            gg, created, idx = gg[ok], created[ok], idx[ok]
            sides = np.where(gg.side == "buy", 1, -1)
            f = features(bars, idx, sides, cp.find(bars), btc, news, created)
            f["r"], f["created"], f["feed"], f["symbol"] = gg.r.to_numpy(), created, f"{g} {tf}", sym
            out.append(f)
    return pd.concat(out, ignore_index=True)


def intraday_trades(cfg, specs, btc, news):
    out = []
    for s in cfg["signals"]:
        if s["name"] not in ("x_crypto_breakout", "x_crypto_pullback", "x_fx_ny_range"):
            continue
        src = Source(**s)
        params = {**cfg["strategies"][src.strategy], **src.params}
        step = pd.Timedelta(minutes={"M15": 15, "H1": 60}[params["timeframe"]])
        for sym in src.symbols:
            bars = load_bars(sym, params["timeframe"])
            bars = bars[~bars.index.duplicated()]
            ex = load_bars(sym, "M5")
            ex = Bars.from_df(ex[~ex.index.duplicated()])
            cost = load_costs(cfg, sym)
            sigs = [x for x in get_strategy(src.strategy).generate(bars, sym, params, specs[sym])
                    if x.created >= pd.Timestamp("2019-06-01", tz="UTC")]
            first = {}
            for x in sigs:
                res = simulate(x, ex, cost.at_price(x.entry))
                if not res.filled:
                    continue
                g = x.oco_group or id(x)
                if g not in first or res.fill_time < first[g][0]:
                    first[g] = (res.fill_time, x, res.r_multiple)
            rows = sorted(first.values(), key=lambda v: v[1].created)
            created = pd.DatetimeIndex([v[1].created for v in rows])
            idx = bars.index.get_indexer(created - step)
            keep = idx >= 0
            sides = np.array([1 if v[1].side == "buy" else -1 for v in rows])[keep]
            f = features(bars, idx[keep], sides, pd.DataFrame(columns=["i", "side"]), btc, news, created[keep])
            f["r"] = np.array([v[2] for v in rows])[keep]
            f["created"], f["feed"], f["symbol"] = created[keep], src.name, sym
            out.append(f)
            print(f"  {src.name} {sym}: {keep.sum()} trades", flush=True)
    return pd.concat(out, ignore_index=True)


def tstat(x, day):
    m = x.mean()
    s = pd.Series(x - m).groupby(day).sum().to_numpy()
    se = np.sqrt((s ** 2).sum()) / len(x)
    return m / se if se else 0.0


def evaluate(df: pd.DataFrame, name: str, model_name: str):
    X_cols = [c for c in df.columns if c not in ("r", "created", "feed", "symbol")]
    X = pd.get_dummies(df[X_cols + ["symbol", "feed"]], columns=["symbol", "feed"], dtype=float)
    y = (df.r > 0).astype(int).to_numpy()
    year = df.created.dt.year.to_numpy()
    kept_mask = np.zeros(len(df), bool)
    tested = np.isin(year, TEST_YEARS)
    by_year = []
    for Y in TEST_YEARS:
        tr, te = year < Y, year == Y
        if te.sum() == 0 or tr.sum() < 100:
            continue
        if model_name == "logistic":
            m = make_pipeline(StandardScaler(), LogisticRegression(max_iter=2000, C=0.5))
            Xtr, Xte = X[tr].fillna(0), X[te].fillna(0)
        else:
            m = HistGradientBoostingClassifier(max_depth=3, learning_rate=0.05, max_iter=200, min_samples_leaf=40)
            Xtr, Xte = X[tr], X[te]
        m.fit(Xtr, y[tr])
        cut = np.median(m.predict_proba(Xtr)[:, 1])          # top half, by the training years' standard
        keep = m.predict_proba(Xte)[:, 1] >= cut
        kept_mask[np.flatnonzero(te)[keep]] = True
        r = df.r.to_numpy()[te]
        by_year.append((Y, len(r), r.mean(), r[keep].mean() if keep.any() else np.nan, r.sum(), r[keep].sum()))
    r = df.r.to_numpy()
    allr, kept = r[tested], r[kept_mask]
    yrs = max(1e-9, (df.created[tested].max() - df.created[tested].min()).days / 365.25)
    diff = np.where(kept_mask[tested], r[tested], 0) * 2 - r[tested]       # kept (x2, half the trades) minus all
    t = tstat(diff, df.created[tested].dt.floor("D").to_numpy())
    every_year = all((k >= a - 1e-9) for _, _, a, k, _, _ in by_year if not np.isnan(k))
    per_year_all, per_year_kept = allr.sum() / yrs, kept.sum() / yrs
    helps = kept.mean() > allr.mean() and t >= 2 and every_year and per_year_kept >= per_year_all
    print(f"{name:24} {model_name:9} | test trades {len(allr):5}: all {allr.mean():+.3f}R ({per_year_all:+.1f}R/yr), "
          f"kept {len(kept):5} {kept.mean():+.3f}R ({per_year_kept:+.1f}R/yr), t {t:+.1f} | "
          + " ".join(f"{Y}:{a:+.2f}->{k:+.2f}" for Y, n, a, k, _, _ in by_year) + f" | {'HELPS' if helps else 'no'}", flush=True)
    return dict(name=name, model=model_name, all=allr.mean(), kept=kept.mean(), t=t, every_year=every_year,
                r_yr_all=per_year_all, r_yr_kept=per_year_kept, helps=helps)


def main():
    cfg = load_config()
    cfg["risk"].update(max_open_trades=10_000, daily_loss_limit_pct=10_000)
    specs = load_specs()
    rt.prepare()
    btc_d = load_bars("BTCUSD", "D1")
    btc = np.sign(btc_d.close - btc_d.close.ewm(span=50, adjust=False).mean()).shift(1)
    btc.index = btc.index.normalize()
    btc = btc[~btc.index.duplicated()]
    news = us_release_days()
    print(f"US release days: {len(news)}", flush=True)
    trend = trend_trades(cfg, specs, btc, news)
    print(f"trend trades: {len(trend)}", flush=True)
    intra = intraday_trades(cfg, specs, btc, news)
    rows = []
    for name, df in [("Trend feeds (tested)", trend)] + [(f, g) for f, g in intra.groupby("feed")]:
        df = df.sort_values("created").reset_index(drop=True)
        for model in ("logistic", "boosting"):
            rows.append(evaluate(df, name, model))
    out = pd.DataFrame(rows)
    out.to_csv("reports/research_learning_2026-12-04.csv", index=False)
    print(f"\nLearning helps in {int(out.helps.sum())} of {len(out)} tests.")
    # what the model leaned on, for the trend feeds (gradient-free: logistic coefficients, all years)
    X_cols = [c for c in trend.columns if c not in ("r", "created", "feed", "symbol")]
    m = make_pipeline(StandardScaler(), LogisticRegression(max_iter=2000, C=0.5))
    m.fit(trend[X_cols].fillna(0), (trend.r > 0).astype(int))
    coef = pd.Series(m[-1].coef_[0], index=X_cols).sort_values()
    print("\nTrend feeds: what goes with winning (+) or losing (-), all years:\n" + coef.round(3).to_string())


if __name__ == "__main__":
    main()
