"""The bot learning from its past trades, without fooling itself.

How it learns (scripts/learn.py, run once a month):
  1. Replays every signal of each feed since 2019 on Elev8's prices and notes what the market looked
     like when the signal fired (the FEATURES below) and whether the trade won.
  2. Walk-forward test: for each year 2022 onwards, a model trained ONLY on the years before it picks
     the half of that year's signals it rates best. The filter is switched on for a feed only if the
     picked trades beat all trades by a clear margin over those unseen years, in every one of them, and
     the feed's total profit per year doesn't drop. Otherwise the feed stays as it is.
  3. Writes the result to state/learned.json. The bot uses it live and tells you what changed.
Each month adds a month of new data (including your live trades' period), so it keeps re-checking.

The model is a logistic regression: a weighted score of the features, small enough to store as plain
numbers and explain ("trades that agree with Bitcoin's trend won more often").
"""
import json
from pathlib import Path

import numpy as np
import pandas as pd

FEATURES = ["atr_pct", "vol_regime", "trend", "slope", "mom20", "rsi", "bar_range", "bar_body", "room",
            "hour_sin", "hour_cos", "weekday", "side", "btc_agree"]
PLAIN = {"atr_pct": "how volatile the market already is", "vol_regime": "volatility picking up vs its usual level",
         "trend": "distance from the 200-candle average", "slope": "how steeply it has already run",
         "mom20": "the move over the last 20 candles", "rsi": "RSI", "bar_range": "size of the signal candle",
         "bar_body": "strength of the signal candle", "room": "room to the 100-candle high/low",
         "hour_sin": "time of day", "hour_cos": "time of day", "weekday": "day of the week",
         "side": "buying rather than selling", "btc_agree": "agreeing with Bitcoin's daily trend"}


def btc_trend(btc_d1: pd.DataFrame) -> pd.Series:
    """+1/-1 for each daily candle: Bitcoin's close above/below its 50-day average, indexed by the time the
    candle CLOSED (so a signal only ever sees days that had finished)."""
    c = btc_d1["close"]
    s = np.sign(c - c.ewm(span=50, adjust=False).mean())
    step = (btc_d1.index[1:] - btc_d1.index[:-1]).min() if len(btc_d1) > 1 else pd.Timedelta(days=1)
    s.index = btc_d1.index + min(step, pd.Timedelta(days=1))
    return s[~s.index.duplicated()]


def features(bars: pd.DataFrame, idx: np.ndarray, sides: np.ndarray, created: pd.DatetimeIndex,
             btc: pd.Series) -> pd.DataFrame:
    """What the market looked like at each signal candle (bars.iloc[idx]); nothing from later candles."""
    h, l, c, o = (bars[k] for k in ("high", "low", "close", "open"))
    pc = c.shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    atr, atr100 = tr.rolling(14).mean(), tr.rolling(100).mean()
    ema200, ema50 = c.ewm(span=200, adjust=False).mean(), c.ewm(span=50, adjust=False).mean()
    d = c.diff()
    rs = d.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean() / (-d.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rsi = (100 - 100 / (1 + rs)).to_numpy()
    hi100, lo100 = h.rolling(100).max(), l.rolling(100).min()
    s = np.asarray(sides, float)
    a = atr.to_numpy()[idx]
    pos = btc.index.searchsorted(created, side="right") - 1
    agree = np.where(pos >= 0, btc.to_numpy()[np.clip(pos, 0, None)], 0.0) * s
    return pd.DataFrame({
        "atr_pct": a / c.to_numpy()[idx] * 100,
        "vol_regime": a / atr100.to_numpy()[idx],
        "trend": s * (c - ema200).to_numpy()[idx] / a,
        "slope": s * (ema50 - ema50.shift(10)).to_numpy()[idx] / a,
        "mom20": s * (c - c.shift(20)).to_numpy()[idx] / a,
        "rsi": np.where(s > 0, rsi[idx], 100 - rsi[idx]),
        "bar_range": (h - l).to_numpy()[idx] / a,
        "bar_body": s * (c - o).to_numpy()[idx] / a,
        "room": np.where(s > 0, (hi100 - c).to_numpy()[idx], (c - lo100).to_numpy()[idx]) / a,
        "hour_sin": np.sin(2 * np.pi * created.hour / 24), "hour_cos": np.cos(2 * np.pi * created.hour / 24),
        "weekday": np.asarray(created.weekday, float),
        "side": s,
        "btc_agree": agree,
    })


class Model:
    """A stored logistic regression: standardise, weigh, squash to a 0-1 'chance of winning' score."""

    def __init__(self, d: dict):
        self.d = d
        self.cols = d["columns"]
        self.mean, self.scale = np.array(d["mean"]), np.array(d["scale"])
        self.coef, self.b, self.cut = np.array(d["coef"]), d["intercept"], d["cut"]

    def score(self, row: dict) -> float:
        x = np.array([float(row.get(c, 0.0) or 0.0) for c in self.cols])
        z = (x - self.mean) / np.where(self.scale > 0, self.scale, 1.0)
        return float(1 / (1 + np.exp(-(z @ self.coef + self.b))))

    def reasons(self, row: dict, n: int = 2) -> list[str]:
        """The features that pushed this signal's score up or down the most, in plain words."""
        x = np.array([float(row.get(c, 0.0) or 0.0) for c in self.cols])
        contrib = (x - self.mean) / np.where(self.scale > 0, self.scale, 1.0) * self.coef
        top = np.argsort(-np.abs(contrib))
        out = []
        for i in top:
            name = self.cols[i]
            if name in PLAIN and PLAIN[name] not in [o[2:] for o in out]:
                out.append(("+ " if contrib[i] > 0 else "- ") + PLAIN[name])
            if len(out) >= n:
                break
        return out


def fit(X: pd.DataFrame, y: np.ndarray, C: float = 0.5) -> dict:
    """Fit the logistic regression (needs scikit-learn, only in scripts/learn.py) and return it as numbers."""
    from sklearn.linear_model import LogisticRegression
    X = X.fillna(0.0)
    mean, scale = X.mean().to_numpy(), X.std(ddof=0).to_numpy()
    Z = (X.to_numpy() - mean) / np.where(scale > 0, scale, 1.0)
    m = LogisticRegression(max_iter=2000, C=C).fit(Z, y)
    p = m.predict_proba(Z)[:, 1]
    return {"columns": list(X.columns), "mean": mean.tolist(), "scale": scale.tolist(), "coef": m.coef_[0].tolist(),
            "intercept": float(m.intercept_[0]), "cut": float(np.median(p))}


def design(df: pd.DataFrame, symbols: list[str]) -> pd.DataFrame:
    """Feature table plus one column per market (so it can learn that a market behaves differently)."""
    X = df[FEATURES].copy()
    for s in symbols:
        X[f"sym_{s}"] = (df["symbol"] == s).astype(float)
    return X


def load(path: Path) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
