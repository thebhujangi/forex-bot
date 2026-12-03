import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from forexbot import learning as ln

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))


def frame(n=1200, seed=1):
    rng = np.random.default_rng(seed)
    c = 100 + rng.normal(0, 1, n).cumsum()
    o = np.r_[c[0], c[:-1]]
    idx = pd.date_range("2024-01-01", periods=n, freq="4h", tz="UTC")
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) + 0.3, "low": np.minimum(o, c) - 0.3, "close": c}, index=idx)


def test_features_never_use_later_candles():
    b = frame()
    btc = ln.btc_trend(frame(400, 2).resample("1D").last().dropna())
    i = np.array([900, 1000])
    sides = np.array([1, -1])
    created = b.index[i] + pd.Timedelta(hours=4)
    full = ln.features(b, i, sides, created, btc)
    cut = ln.features(b.iloc[:1001], i, sides, created, btc)       # nothing after the signal candle
    pd.testing.assert_frame_equal(full, cut)


def test_bitcoin_trend_only_counts_finished_days():
    d = frame(300, 3).resample("1D").agg({"open": "first", "high": "max", "low": "min", "close": "last"})
    s = ln.btc_trend(d)
    assert (s.index == d.index + pd.Timedelta(days=1)).all()       # known once the day has closed


def test_a_stored_model_scores_like_the_fitted_one_and_survives_json():
    rng = np.random.default_rng(4)
    X = pd.DataFrame({"atr_pct": rng.normal(size=500), "btc_agree": rng.choice([-1.0, 1.0], 500)})
    y = (X.btc_agree + rng.normal(0, 1, 500) > 0).astype(int).to_numpy()
    m = ln.Model(json.loads(json.dumps(ln.fit(X, y))))
    assert m.score({"atr_pct": 0, "btc_agree": 1}) > m.score({"atr_pct": 0, "btc_agree": -1})
    assert m.reasons({"atr_pct": 0, "btc_agree": 1})[0] == "+ agreeing with Bitcoin's daily trend"


def test_learned_filter_holds_back_low_scores_and_passes_everything_when_off(monkeypatch, tmp_path):
    import run_bot as rb
    from forexbot.config import load_config
    from forexbot.models import Signal
    monkeypatch.setattr(rb, "LEARNED_FILE", tmp_path / "learned.json")
    bot = rb.Bot.__new__(rb.Bot)
    bot.cfg = load_config()
    src = next(rb.Source(**s) for s in bot.cfg["signals"] if s["name"] == "crypto_trend_4h")
    b = frame()
    bot.market = type("M", (), {"bars": lambda self, sym, tf, n, confirmed=False: b if tf == "H4" else
                                b.resample("1D").agg({"open": "first", "high": "max", "low": "min", "close": "last"})})()
    sig = Signal(strategy="daily_trend", symbol="BTCUSD", side="buy", order_type="market",
                 created=b.index[1000] + pd.Timedelta(hours=4), entry=float(b.close.iloc[1000]),
                 sl=float(b.close.iloc[1000]) - 5, tp1=None)
    assert bot.learned_filter(src, "BTCUSD", sig) == (True, "")             # no check has run: unchanged
    cols = ln.FEATURES + [f"sym_{s}" for s in src.symbols]
    model = {"columns": cols, "mean": [0.0] * len(cols), "scale": [1.0] * len(cols), "coef": [0.0] * len(cols),
             "intercept": -2.0, "cut": 0.5}
    (tmp_path / "learned.json").write_text(json.dumps({"feeds": {"crypto_trend_4h": {"enabled": True, "model": model}}}))
    keep, note = bot.learned_filter(src, "BTCUSD", sig)
    assert keep is False and "score 0.12" in note
