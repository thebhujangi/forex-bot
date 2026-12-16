"""Telegram trading assistant. Places a trade only when you tap "Place trade" on a signal; otherwise it
only reads prices/your account and messages you.

Three ways to run it:
  (default)        On your PC with MT5: signals, follow-ups, news, headlines, crowd, AND it watches
                   your MT5 trades (no stop loss, breakeven, daily loss...). Commands in Telegram.
  --cloud          In the cloud (GitHub Actions): same signals/news/commands, prices from free web
                   APIs. Can't see your MT5 account.
  --monitor-only   On your PC while the cloud copy runs: ONLY watches your MT5 trades and sends
                   warnings. Doesn't read commands or send signals, so the two never clash.
  --minutes N      Stop after N minutes (the cloud runs it in 15-minute shifts).

Usage: double-click "Start Bot.bat", or  .venv\\Scripts\\python scripts\\run_bot.py [options]
"""
import argparse
import html
import http.client
import json
import ssl
import subprocess
import sys
import time
import traceback
import urllib.error
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pandas as pd

from forexbot import DATA_DIR, STATE_DIR
from forexbot import headlines as hl
from forexbot import myfxbook as fxb
from forexbot import grok
from forexbot import executor as ex
from forexbot import learning as ln
from forexbot import prop
from forexbot import review
from forexbot import grok_trades as gt
from forexbot.analysis import briefing, levels, market_line
from forexbot.assistant import MonitorContext, check_positions, position_size
from forexbot.config import load_config
from forexbot.feeds import ApiMarket, FeedError, Mt5Market
from forexbot.instruments import load_costs, load_specs
from forexbot import news_effects as fxn
from forexbot.models import Signal
from forexbot.news import fetch_events, relevant
from forexbot.signals import (HISTORY_COLUMNS, Source, cancel_sibling, copy_buttons, follow, follow_replay,
                              format_pair, format_signal, from_dict, history_row, new_signals, reversal_alert,
                              signal_from_dict, FEED_NAMES, COMPARE_COLUMNS, compare_lines, compare_row,
                              to_dict, track, weekly_report)
from forexbot.strategies import chart_patterns as cp
from forexbot.strategies.common import parse_hm
from forexbot.trades import closed_message, link_message, match_signal
from forexbot.telegram import Telegram, TelegramError, load_env
from forexbot.timeutils import NEW_YORK, ROLLOVER_SHIFT, TIMEFRAME_MINUTES, trading_day

sys.stdout.reconfigure(encoding="utf-8")
HISTORY_FILE = STATE_DIR / "signal_history.csv"
GROK_FILE = STATE_DIR / "grok_calls.csv"           # paper-only Grok experiment
COMPARE_FILE = STATE_DIR / "closes_vs_plan.csv"   # your closes next to the plan's result
LEARNED_FILE = STATE_DIR / "learned.json"         # monthly learning check (scripts/learn.py)
LEAN_FILE = STATE_DIR / "news_lean.csv"            # headline lean at each signal, to test later
LOG_FILE = DATA_DIR / "bot.log"

HELP = """<b>Forex Bot assistant</b>
I send signals and warnings. Tap ✅ <b>Place trade</b> under a signal and I put it into MT5 for you
(entry, stop loss, take profit, lot size), then move its stop, delete unused orders and close it on
time as the plan says. Tap ❌ <b>Skip trade</b> and nothing is placed. I never trade without your tap.

<b>Signals</b> (sent automatically, you don't need to ask)
📅 LONG-TERM: tested trend signals (only strategies that passed testing on Elev8 prices).
I watch your MT5 account: trades you open are linked to my signals automatically, and you get a
✅ message the moment you close one. I tell you when to move your stop, when it's hit, and if a
trend reverses.
⚗️ EXPERIMENTAL: feeds that failed testing (intraday, chart patterns) and Grok AI trades (Grok looks at your
markets every hour; the bot only sends trades that pass its safety rules). Demo practice only.

<b>Commands</b>
/markets: the price each market needs to reach for its next signal
/patterns: chart patterns on your markets now, with how each did in testing
/learn: what the bot has learned (monthly check) and lessons from your trades and closes
/auto: auto-place times for tested signals (/auto off, /auto on, /auto 23:30-07:30)
/patterns off, /patterns on: stop or restart chart-pattern signals
/grok: how Grok's trades are doing vs what Grok costs, plus its daily calls
/grok off, /grok on: stop or restart Grok's trade signals
/signals: signals I'm following right now
/report: report card (also sent every Sunday 8pm)
/headlines: latest news about your markets
/news: big scheduled news in the next 24 hours
/crowd: what % of retail traders are buying vs selling
/size XAUUSD 4105.5 4098: lot size for entry 4105.5, stop 4098
/size XAUUSD 4098: same, using the current price as entry
/status: your MT5 balance and open trades (PC only)
/help: this message"""


def log(msg: str):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def last_close_time(tf: str, now: pd.Timestamp) -> pd.Timestamp:
    """When the most recent candle of this timeframe closed (by the clock, no data needed)."""
    if tf == "D1":
        ny = now.tz_convert(NEW_YORK)
        roll = ny.normalize() + pd.Timedelta(hours=17)
        if ny < roll:
            roll -= pd.Timedelta(days=1)
        return roll.tz_convert("UTC")
    if tf == "H4":                      # 4-hour candles follow the Elev8 server clock, not UTC
        loc = now.tz_convert("Europe/Athens").tz_localize(None).floor("4h")
        return loc.tz_localize("Europe/Athens", ambiguous=True, nonexistent="shift_forward").tz_convert("UTC")
    return now.floor(f"{TIMEFRAME_MINUTES[tf]}min")


def fx_market_open(now: pd.Timestamp) -> bool:
    """Forex/gold trade from Sunday 17:00 to Friday 17:00 New York."""
    ny = now.tz_convert(NEW_YORK)
    wd, h = ny.weekday(), ny.hour
    return not (wd == 5 or (wd == 4 and h >= 17) or (wd == 6 and h < 17))


CRYPTO = {"BTCUSD", "ETHUSD", "XRPUSD", "SOLUSD", "BNBUSD", "LTCUSD", "DOGEUSD", "ADAUSD"}
NETWORK_ERRORS = (TimeoutError, ConnectionError, urllib.error.URLError, ssl.SSLError, http.client.HTTPException)


class Bot:
    def __init__(self, cfg: dict, cloud: bool = False, monitor_only: bool = False):
        self.cfg, self.bc = cfg, cfg["bot"]
        self.cloud, self.monitor_only = cloud, monitor_only
        # The PC trade monitor keeps its own memory so it never clashes with the signal bot.
        self.state_file = STATE_DIR / ("monitor_state.json" if monitor_only else "bot_state.json")
        self.tz = self.bc["timezone"]
        self.tg = Telegram()
        self.specs = load_specs()
        self.costs = {}
        self.mt5 = None
        self.names: dict[str, str] = {}
        self.sources = [x for x in (Source(**s) for s in cfg.get("signals", [])) if x.enabled]
        gt_cfg = cfg.get("grok_trades") or {}
        # Grok's trades are made by grok_trades(), not by a strategy, so this feed isn't in self.sources.
        self.grok_src = Source(name="x_grok", strategy="grok", symbols=gt_cfg.get("symbols", []), horizon="INTRADAY",
                               tier=gt_cfg.get("tier", "⚗️ EXPERIMENTAL"), stats=gt_cfg.get("stats", ""),
                               experimental=True)
        self.state = self._load_state()
        self.tracked = [from_dict(d) for d in self.state.get("tracked", [])]
        self.headlines: list = []
        self._errors: dict = {}             # job -> (last error text, when it was logged)
        self.fxb = fxb.Myfxbook()
        self.market = ApiMarket(load_env().get("TWELVEDATA_API_KEY", "")) if cloud else None
        # On a PC with MT5 the prices are Elev8's own and free to read, so watch them every few
        # seconds. The cloud copy pays for each price request, so it looks less often.
        self.every = ({"loop": self.bc["check_seconds"], "scan": 60, "follow": 300, "intraday": 240, "longterm": 3300}
                      if cloud else {"loop": self.bc.get("live_check_seconds", 2), "scan": 2, "follow": 2,
                                     "intraday": 0, "longterm": 0})

    @property
    def all_symbols(self) -> list[str]:
        """Every market the bot may need prices for: watched ones, every feed's (switched off ones too, because
        their signals already sent are still followed) and any market with a signal still being followed."""
        syms = list(self.bc["watch_symbols"])
        for s in self.cfg.get("signals", []):
            syms += [x for x in s["symbols"] if x not in syms]
        syms += [t.symbol for t in getattr(self, "tracked", []) if t.active and t.symbol not in syms]
        return list(dict.fromkeys(syms))

    def due(self, name: str, seconds: float) -> bool:
        """Simple timers that survive restarts (the cloud copy restarts every 15 minutes)."""
        timers = self.state.setdefault("timers", {})
        if time.time() - timers.get(name, 0) < seconds:
            return False
        timers[name] = time.time()
        return True

    # ---------- state ----------
    def _load_state(self) -> dict:
        s = {"sent": {}, "offset": None, "initial_sl": {}, "day": None, "day_start_equity": 0.0,
             "last_brief": None, "tracked": [], "last_signal_bar": {}}
        if self.state_file.exists():
            s.update(json.loads(self.state_file.read_text(encoding="utf-8")))
        return s

    def _save_state(self):
        now = pd.Timestamp.now(tz="UTC")
        self.state["sent"] = {k: v for k, v in self.state["sent"].items()
                              if v >= (now - pd.Timedelta(days=7)).isoformat()}
        old = (now - pd.Timedelta(days=30)).isoformat()
        self.tracked = [t for t in self.tracked if t.active or not t.recorded or t.created >= old]
        self.state["tracked"] = [to_dict(t) for t in self.tracked]
        self.state_file.write_text(json.dumps(self.state, indent=1), encoding="utf-8")

    def send_once(self, key: str, text: str, buttons=None):
        if key in self.state["sent"]:
            return
        self.tg.send(text, buttons=buttons)
        self.state["sent"][key] = pd.Timestamp.now(tz="UTC").isoformat()
        log(f"sent alert {key}")

    # ---------- MT5 (PC only) ----------
    def ensure_mt5(self) -> bool:
        if self.cloud:
            return False
        if self.mt5 is not None and self.mt5.terminal_info() is not None and self.mt5.account_info():
            return True
        from forexbot import mt5_client as m
        try:
            self.mt5 = m.connect(self.cfg)
            self.names = {s: m.resolve_symbol(self.mt5, s, self.cfg.get("symbol_map")) for s in self.all_symbols}
            for s, name in self.names.items():
                self.specs[s] = m.symbol_spec(self.mt5, s, name)
            self.market = Mt5Market(self.mt5, self.names, self.cfg["broker"]["server_time"])
            self.state["sent"].pop("mt5_down", None)
            return True
        except Exception as e:
            self.mt5 = None
            log(f"MT5 not available: {e}")
            self.send_once("mt5_down", "🔌 <b>Can't reach MT5 on your PC.</b> Open MetaTrader 5 and log in; "
                                       "I'll reconnect automatically.")
            return False

    def market_ready(self) -> bool:
        return self.cloud or self.ensure_mt5()

    def balance(self) -> float:
        if self.ensure_mt5():
            return self.mt5.account_info().balance
        return float(self.cfg["account"]["starting_balance"])

    def cost(self, symbol: str, price: float):
        if symbol not in self.costs:
            self.costs[symbol] = load_costs(self.cfg, symbol)
        return self.costs[symbol].at_price(price)

    # ---------- commands ----------
    def handle_updates(self, wait: int):
        for u in self.tg.updates(self.state["offset"], timeout=wait):
            self.state["offset"] = u["update_id"] + 1
            if "callback_query" in u:
                self.handle_button(u["callback_query"])
                continue
            msg = u.get("message") or {}
            if str(msg.get("chat", {}).get("id")) != str(self.tg.chat_id):
                continue   # only you can use this bot
            text = (msg.get("text") or "").strip()
            if not text.startswith("/"):
                continue
            cmd, *args = text.split()
            cmd = cmd.split("@")[0].lower()
            try:
                reply = {"/size": self.cmd_size, "/news": self.cmd_news, "/status": self.cmd_status,
                         "/signals": self.cmd_signals, "/markets": self.cmd_markets, "/grok": self.cmd_grok, "/crowd": self.cmd_crowd, "/report": self.cmd_report,
                         "/headlines": self.cmd_headlines, "/patterns": self.cmd_patterns, "/learn": self.cmd_learn,
                         "/auto": self.cmd_auto,
                         "/help": lambda a: HELP, "/start": lambda a: HELP}.get(cmd, lambda a: None)(args)
            except Exception as e:
                reply = f"Sorry, that didn't work: {html.escape(str(e))}"
            self.tg.send(reply or "I don't know that command. Send /help.")
            log(f"command {cmd}")

    def handle_button(self, q: dict):
        if str(q.get("message", {}).get("chat", {}).get("id")) != str(self.tg.chat_id):
            return
        action, _, ids = (q.get("data") or "").partition(":")
        targets = [t for t in self.tracked if t.id in ids.split(",") and t.active]
        if not targets:
            self.tg.answer_button(q["id"], "That signal is already finished.")
            return
        if action == "closed":
            for t in targets:
                # Long-term signals are market orders (live from the start); intraday ones only
                # once their pending order has triggered. Unfilled orders close at 0.
                live = t.fill_notified or t.horizon == "LONG-TERM"
                price = self.market.price(t.symbol, t.side) if live and self.market_ready() else None
                t.close(price if price is not None else t.entry, outcome="closed_in_mt5")
            self.tg.answer_button(q["id"], "Got it")
            self.tg.send(f"👍 OK, {targets[0].symbol} is finished. No more messages about it.")
            log(f"signal {ids} closed by you")
            return
        if action == "place":
            self.tg.answer_button(q["id"], "Placing it in MT5...")
            self.tg.send(self.execute(targets))
            return
        for t in targets:                    # "placed" = buttons on messages from before 27 Nov
            t.status = "placed" if action == "placed" else "skipped"
            t.placed = t.status == "placed"
        self.tg.answer_button(q["id"], "Got it")
        t = targets[0]
        both = " orders" if len(targets) > 1 else ""
        if t.status == "placed":
            self.tg.send(f"👍 Following your {t.symbol}{both}. Make sure every stop loss is set in MT5. "
                         f"I'll message you when anything changes.")
        else:
            self.tg.send(f"OK, skipped {t.symbol}{both}. I'll still score it in the weekly report.")
        log(f"signal {ids} {t.status}")

    # ---------- placing and managing trades in MT5 (only after you tap "Place trade") ----------
    def execute(self, targets: list) -> str:
        if not self.ensure_mt5():
            return "❌ <b>Not placed:</b> I can't reach MT5 right now. Place it yourself, or tap again in a minute."
        why = ex.ready(self.mt5)
        if why:
            return f"❌ <b>Not placed:</b> {html.escape(why)}. Fix that and tap ✅ Place trade again."
        balance, risk = self.balance(), self.cfg["risk"]["risk_per_trade_pct"]
        lines = []
        for t in targets:
            spec, f = self.specs[t.symbol], self.specs[t.symbol].fmt
            pos, orders = ex.ours(self.mt5, t.id)
            if t.auto or pos or orders:
                lines.append(f"• {t.symbol} {t.side.upper()}: already placed, nothing new sent.")
                continue
            if t.signal:
                sig = signal_from_dict(t.signal)
            else:                            # long-term trend signals are market orders with no target
                sig = Signal(strategy=t.source, symbol=t.symbol, side=t.side, order_type="market",
                             created=pd.Timestamp(t.created), entry=t.entry, sl=t.sl, tp1=t.tp1,
                             trail_distance=t.trail_distance)
            room, group = None, None
            for gname, g in (self.cfg["risk"].get("groups") or {}).items():
                if t.symbol in g["symbols"]:
                    used = ex.group_risk(self.mt5, self.names, self.specs, g["symbols"])
                    room, group = balance * g["max_pct"] / 100 - used, (gname, g["max_pct"], used)
            p_room = self.prop_room()
            if p_room is not None:
                if p_room[0] < (room if room is not None else float('inf')):
                    lines.append(f"• Prop {p_room[1]}: ${max(p_room[0], 0):,.2f} of room left for new risk.")
                room = p_room[0] if room is None else min(room, p_room[0])
            res = ex.place(self.mt5, self.names[t.symbol], sig, spec, t.id, balance, risk, sl=t.cur_sl, room_usd=room)
            if group:
                lines.append(f"• {group[0].replace('_', ' & ')} trades already open risk {group[2] / balance * 100:.1f}% "
                             f"of your account (limit {group[1]:g}%).")
            if any(r.ok for r in res):
                t.auto, t.placed, t.status = True, True, "placed"
            lines += [("✅ " if r.ok else "❌ ") + html.escape(r.text) for r in res]
            log(f"signal {t.id} place trade: " + "; ".join(r.text for r in res))
        ok = any(x.startswith("✅") for x in lines)
        head = (f"🤖 <b>Placed in MT5: {targets[0].symbol}</b>" if ok else f"⚠️ <b>Not placed: {targets[0].symbol}</b>")
        tail = ("\nI'll move the stop, delete unused orders and close on time for you, and tell you each time."
                if ok else "\nNothing was left half-placed. You can still place it yourself.")
        return head + "\n" + "\n".join(lines) + tail

    def auto_window(self) -> bool:
        a = self.bc.get("auto_place") or {}
        on = self.state.get("auto_on", a.get("enabled", False))
        if not on:
            return False
        start, end = (parse_hm(x) for x in self.state.get("auto_hours", [a.get("start", "00:00"), a.get("end", "08:00")]))
        now = pd.Timestamp.now(tz=self.tz).time()
        return start <= now < end if start < end else (now >= start or now < end)

    def cmd_auto(self, args=None) -> str:
        a = self.bc.get("auto_place") or {}
        if args:
            x = args[0].lower()
            if x in ("on", "off"):
                self.state["auto_on"] = x == "on"
            elif "-" in x:
                s, e = x.split("-", 1)
                parse_hm(s), parse_hm(e)
                self.state["auto_hours"], self.state["auto_on"] = [s, e], True
            log(f"auto-place set to {args[0]} by you")
        on = self.state.get("auto_on", a.get("enabled", False))
        s, e = self.state.get("auto_hours", [a.get("start", "00:00"), a.get("end", "08:00")])
        return (f"😴 Auto-place is <b>on</b> from {s} to {e} (Malaysia time): tested signals in those hours go "
                f"straight into MT5 and I message you what I placed. Other times I wait for your tap." if on else
                "Auto-place is <b>off</b>: every signal waits for your tap. /auto on to switch it back on.")

    # ---------- prop-firm rules (forexbot/prop.py) ----------
    def prop_limits(self):
        p = self.cfg.get("prop_rules") or {}
        if not p.get("enabled") or not self.ensure_mt5():
            return None
        acc = self.mt5.account_info()
        st = self.state.setdefault("prop", {})
        if "initial" not in st:                      # practice challenge starts now
            st.update(initial=acc.balance, started=pd.Timestamp.now(tz="UTC").isoformat(), step=1,
                      lowest=acc.equity, worst_day_pct=0.0)
        day = prop.day_key(pd.Timestamp.now(tz="UTC"))
        if st.get("day") != day:                     # new day at the firm: its starting balance is the reference
            st["day"], st["day_start"] = day, acc.balance
        lim = prop.Limits(st["initial"], p.get("daily_loss_pct", 5.0), p.get("max_loss_pct", 10.0), p.get("buffer_pct", 1.0))
        return lim, st, acc

    def prop_room(self):
        got = self.prop_limits()
        if got is None:
            return None
        lim, st, acc = got
        open_risk = ex.group_risk(self.mt5, self.names, self.specs, list(self.specs))
        return lim.room(acc.equity, st["day_start"], open_risk)

    def prop_watch(self):
        """Every minute: track the challenge (worst day, lowest point, targets) and warn near a limit."""
        if self.cloud or not self.due("prop", 60):
            return
        got = self.prop_limits()
        if got is None:
            return
        lim, st, acc = got
        st["lowest"] = min(st.get("lowest", acc.equity), acc.equity)
        day_pct = (acc.equity - st["day_start"]) / st["initial"] * 100
        st["worst_day_pct"] = min(st.get("worst_day_pct", 0.0), day_pct)
        targets = (self.cfg.get("prop_rules") or {}).get("targets", [10.0, 5.0])
        gain = (acc.balance / st["initial"] - 1) * 100
        step = st.get("step", 1)
        if step <= len(targets) and gain >= targets[step - 1]:
            self.queue(f"prop_step:{step}", f"🎉 <b>Practice challenge step {step} passed</b>: {gain:+.2f}% "
                       f"(target +{targets[step - 1]:g}%). On a real challenge you'd now move to "
                       + (f"step {step + 1}." if step < len(targets) else "the funded account."))
            st["step"] = step + 1
        for name, used, limit in (("daily", -day_pct, lim.daily_loss_pct), ("total", (1 - acc.equity / st["initial"]) * 100, lim.max_loss_pct)):
            if used >= 0.6 * limit:
                self.send_once(f"prop_warn:{name}:{st['day'] if name == 'daily' else 'all'}",
                               f"⚠️ <b>Prop {name} loss at {used:.1f}%</b> of the {limit:g}% limit. I won't open trades "
                               f"that could break it; consider closing losing trades yourself.")

    def prop_lines(self) -> list[str]:
        got = self.prop_limits()
        if got is None:
            return []
        lim, st, acc = got
        return prop.progress_lines(st["initial"], acc.balance, acc.equity, st.get("worst_day_pct", 0.0),
                                   st.get("lowest", acc.equity), st["started"], st.get("step", 1),
                                   (self.cfg.get("prop_rules") or {}).get("targets", [10.0, 5.0]), lim)

    def manage(self, t, key: str, text: str) -> str:
        """Do in MT5 what a follow-up message asks, for trades the bot placed. Returns the message to send."""
        kind = key.split(":")[0]
        target = t
        if kind in ("oco", "reverse"):       # these keys carry the id of the trade to act on
            target = next((x for x in self.tracked if x.id == key.split(":")[1]), None)
        if target is None or not target.auto or target.status == "shadow" or not self.ensure_mt5():
            return text
        f, digits = self.specs[target.symbol].fmt, self.specs[target.symbol].digits
        name = f"{target.side.upper()} {target.symbol}"
        try:
            if kind == "trail":
                bad = ex.move_stop(self.mt5, target.id, target.cur_sl, digits)
                done = f"🤖 <b>Stop moved in MT5: {name}</b> to {f(target.cur_sl)}."
            elif kind in ("oco", "expired"):
                n, bad = ex.delete_pending(self.mt5, target.id)
                done = f"🤖 <b>Deleted {n} unused pending order(s) in MT5: {name}</b>. Nothing to do."
            elif kind == "exit" and key.endswith(":tp1") and (target.signal or {}).get("tp2") is not None:
                bad = ex.breakeven(self.mt5, target.id, digits)
                done = f"🤖 <b>First target hit: {name}</b>. I moved the stop on the rest to its entry, so it can't lose."
            elif (kind == "exit" and key.endswith(":time")) or kind == "reverse":
                n, bad = ex.close_all(self.mt5, target.id)
                why = "the time limit is up" if kind == "exit" else "the trend reversed"
                done = f"🤖 <b>Closed in MT5: {name}</b> ({why}). You'll get the result in a moment."
            else:
                return text
        except Exception as e:                 # never lose the instruction because MT5 hiccuped
            bad, done = [str(e)], ""
        if bad:
            log(f"manage {key}: " + "; ".join(bad))
            return f"⚠️ <b>I couldn't do this in MT5</b> ({html.escape('; '.join(bad))}). Please do it yourself:\n\n{text}"
        log(f"manage {key}: done")
        return done

    def current_r(self, t) -> float | None:
        price = self.market.price(t.symbol, t.side) if self.market_ready() else None
        risk = abs(t.entry - t.sl)
        return t.sign * (price - t.entry) / risk if price and risk else None

    def save_compares(self):
        """When the plan behind a trade you closed has ended, write both results side by side."""
        done = [t for t in self.tracked if t.user and t.user.get("by_you") and t.status == "closed"
                and not t.user.get("logged")]
        if not done:
            return
        pd.DataFrame([compare_row(t) for t in done], columns=COMPARE_COLUMNS).to_csv(
            COMPARE_FILE, mode="a", header=not COMPARE_FILE.exists(), index=False)
        for t in done:
            t.user["logged"] = True
            log(f"signal {t.id}: plan ended ({t.outcome}, {t.result_r:+.2f}x) vs your close {t.user['profit']:+.2f} USD")

    def compare_report(self) -> list[str]:
        rows = pd.read_csv(COMPARE_FILE) if COMPARE_FILE.exists() else pd.DataFrame(columns=COMPARE_COLUMNS)
        running = [(t, self.current_r(t)) for t in self.tracked if t.status == "shadow" and t.user]
        fmt = {s: sp.fmt for s, sp in self.specs.items()}
        return compare_lines(rows, running, fmt, self.tz, pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=7))

    def save_history(self):
        self.save_compares()
        done = [t for t in self.tracked if t.status == "closed" and not t.recorded]
        if not done:
            return
        new = not HISTORY_FILE.exists()
        pd.DataFrame([history_row(t) for t in done], columns=HISTORY_COLUMNS).to_csv(
            HISTORY_FILE, mode="a", header=new, index=False)
        for t in done:
            t.recorded = True

    def cmd_report(self, args=None) -> str:
        self.save_history()
        hist = pd.read_csv(HISTORY_FILE) if HISTORY_FILE.exists() else pd.DataFrame(columns=HISTORY_COLUMNS)
        now = pd.Timestamp.now(tz="UTC")
        account = positions = None
        if self.ensure_mt5():
            from forexbot import mt5_client as m
            positions = [f"• {p.side.upper()} {p.symbol} {p.lots:g} lots @ {self.specs[p.symbol].fmt(p.open_price)} · "
                         f"${p.profit:+,.2f}" for p in m.open_positions(self.mt5, list(self.specs))]
            deals = self.mt5.history_deals_get((now - pd.Timedelta(days=7)).to_pydatetime(),
                                               (now + pd.Timedelta(days=1)).to_pydatetime()) or ()
            closing = [d for d in deals if d.entry == self.mt5.DEAL_ENTRY_OUT]
            account = {"trades": len(closing), "profit": sum(d.profit + d.swap + d.commission for d in closing),
                       "balance": self.mt5.account_info().balance}
        open_sigs = [(t, self.current_r(t)) for t in self.tracked if t.active]
        balance, risk = self.balance(), self.cfg["risk"]["risk_per_trade_pct"]
        targets = self.cfg.get("targets") or {}
        text = weekly_report(hist, open_sigs, now, account, per_r=balance * risk / 100,
                             start_balance=balance, risk_pct=risk, target_pct=targets.get("monthly_return_pct"),
                             tested_pct=targets.get("tested_monthly_pct"), tested={s.name for s in self.sources if not s.experimental}, positions=positions)
        try:
            text += "\n" + "\n".join(self.compare_report())
            text += "\n".join(self.prop_lines())
        except Exception as e:
            log(f"closes-vs-plan section skipped: {e}")
        if self.grok_trade_lines(hist):
            text += "\n\n" + "\n".join(self.grok_trade_lines(hist))
        if (self.cfg.get("grok") or {}).get("enabled") and GROK_FILE.exists():
            text += "\n\n" + "\n".join(grok.report_lines(grok.load(GROK_FILE)))
        return text

    # ---------- Grok experiment (paper only) ----------
    def grok_daily(self):
        """Once a day: ask Grok for a 24-hour call per market and log it. Hourly: score old calls.
        Never sent as signals, never traded: see forexbot/grok.py."""
        g = self.cfg.get("grok") or {}
        if self.cloud or not g.get("enabled") or not self.market_ready():
            return
        df = grok.load(GROK_FILE)
        if self.due("grok_score", 3600) and df["price_24h"].isna().any():
            save_needed = df["price_24h"].notna().sum()
            df = grok.score(df, self.price_at)
            if df["price_24h"].notna().sum() != save_needed:
                grok.save(df, GROK_FILE)
        key = load_env().get("XAI_API_KEY")
        now_local, now = pd.Timestamp.now(tz=self.tz), pd.Timestamp.now(tz="UTC")
        at = parse_hm(g.get("time", "08:10"))
        if self.state.get("last_grok") == str(now_local.date()) or (now_local.hour, now_local.minute) < (at.hour, at.minute):
            return
        if not key:
            if not self.state.get("grok_no_key_logged"):
                log("Grok experiment waiting: add XAI_API_KEY to .env")
                self.state["grok_no_key_logged"] = True
            return
        syms = [s for s in g.get("symbols", []) if s in self.specs and (s in CRYPTO or fx_market_open(now))]
        facts, trends = [], {}
        for s in syms:
            d1 = self.market.bars(s, "D1", 160)
            price = self.market.price(s, "buy") or float(d1["close"].iloc[-1])
            facts.append(grok.market_facts(s, d1, price))
            lv = levels(d1)
            trends[s] = lv["trend"] if lv else "sideways"
        try:
            events = [f"{e.time.tz_convert('UTC'):%a %H:%M} UTC {e.currency} {e.title}"
                      for e in relevant(fetch_events(), syms, now, now + pd.Timedelta(hours=24))]
        except Exception:
            events = []
        prompt = grok.build_prompt(facts, [h.title for h in self.headlines], events, now)
        calls, model = grok.ask(key, g.get("model", "grok-4.7"), prompt)
        by_sym = {f["symbol"]: f["price_now"] for f in facts}
        rows = [dict(time=now, symbol=c["symbol"], price=by_sym.get(c["symbol"]), call=c["call"],
                     confidence=c["confidence"], reason=c["reason"], model=model, trend=trends.get(c["symbol"]),
                     price_24h=None, move_pct=None, correct=None, trend_correct=None)
                for c in calls if c["symbol"] in by_sym]
        df = pd.concat([df, pd.DataFrame(rows)], ignore_index=True) if len(df) else pd.DataFrame(rows)
        grok.save(df, GROK_FILE)
        self.state["last_grok"] = str(now_local.date())
        log(f"Grok ({model}) made {len(rows)} paper calls: " + ", ".join(f"{r['symbol']} {r['call']}" for r in rows))

    def grok_trades(self):
        """Every hour, just after the hourly candle closes: Grok proposes trades on the live Elev8
        candles, the guard rules in forexbot/grok_trades.py filter them, the rest go out as ⚗️ Grok
        signals and are followed like any other. Pauses itself when the results are clearly losing,
        and stops for the day at the spending limit."""
        g = self.cfg.get("grok_trades") or {}
        if self.cloud or not g.get("enabled") or self.state.get("grok_paused") or not self.market_ready():
            return
        now = pd.Timestamp.now(tz="UTC")
        slot = now.floor(f"{g.get('every_minutes', 60)}min")
        if self.state.get("grok_trades_slot") == slot.isoformat() or now - slot < pd.Timedelta(minutes=1):
            return
        self.state["grok_trades_slot"] = slot.isoformat()
        hist = pd.read_csv(HISTORY_FILE) if HISTORY_FILE.exists() else pd.DataFrame(columns=HISTORY_COLUMNS)
        why = gt.breaker(hist, self.state.get("grok_since"), g.get("pause_after_trades", 10),
                         g.get("pause_below_r", -0.2), g.get("pause_loss_r", 5))
        if why:
            self.state["grok_paused"] = True
            self.queue(f"grok_paused:{now:%Y%m%d%H}",
                       f"⏸️ <b>Grok trade signals paused.</b> {why}, so it's losing you money. Trades already "
                       f"sent are still followed. Send <code>/grok on</code> to start it again.")
            log(f"Grok trades paused: {why}")
            return
        key = load_env().get("XAI_API_KEY")
        spend = self.state.setdefault("grok_spend", {})
        day = str(now.tz_convert(self.tz).date())
        if not key or spend.get(day, 0) >= g.get("daily_budget_usd", 1.0):
            return
        busy = {t.symbol for t in self.tracked if t.active and t.source == self.grok_src.name}
        snaps = {}
        for s in [s for s in g.get("symbols", []) if s in self.specs and s not in busy]:
            if s not in CRYPTO and not fx_market_open(now):
                continue
            try:
                d1, h1, m15 = (self.market.bars(s, tf, n) for tf, n in (("D1", 160), ("H1", 40), ("M15", 20)))
            except FeedError as e:
                log(f"Grok trades: no prices for {s}: {e}")
                continue
            bid, ask = self.market.price(s, "buy"), self.market.price(s, "sell")
            lv = levels(d1)
            if bid and ask and lv and len(h1) >= 20:
                snaps[s] = gt.snapshot(s, self.specs[s], h1, m15, d1, bid, ask, lv["trend"])
        if not snaps:
            return
        try:
            events = fetch_events()
        except Exception:
            events = []
        recent = [h.title for h in self.headlines if h.time >= now - pd.Timedelta(hours=6)]
        soon = [f"{e.time.tz_convert('UTC'):%a %H:%M} UTC {e.currency} {e.title}"
                for e in relevant(events, list(snaps), now, now + pd.Timedelta(hours=12))]
        try:
            props, usage = gt.ask(key, g.get("model", "grok-4.7"),
                                  gt.build_prompt(list(snaps.values()), soon, now, recent))
        except urllib.error.HTTPError as e:      # e.g. the xAI credit has run out: say so once a day
            self.send_once(f"grok_api:{day}", f"⚠️ <b>Grok trade signals can't reach Grok</b> (xAI said: {e.code} "
                                              f"{html.escape(str(e.reason))}). If your credit has run out, top it up at "
                                              f"console.x.ai; I'll keep trying every hour.")
            raise
        cost = gt.cost_usd(usage, g.get("price_in_per_m", 2.0), g.get("price_out_per_m", 6.0))
        spend[day] = spend.get(day, 0) + cost
        self.state["grok_spend"] = {d: v for d, v in spend.items() if d >= str((now - pd.Timedelta(days=60)).date())}
        self.state["grok_spend_total"] = self.state.get("grok_spend_total", 0) + cost
        sent, held = [], []
        for p in props:
            snap = snaps.get(p["symbol"])
            if snap is None:
                continue
            sig, reason = gt.to_signal(p, snap, self.specs[p["symbol"]], events, now, g.get("rules"))
            if sig is None:
                if reason != "no trade":
                    held.append(f"{p['symbol']} {p['action']} ({reason})")
                continue
            self.send_signals(self.grok_src, sig.symbol, [sig], events)
            sent.append(f"{sig.symbol} {sig.side}")
        log(f"Grok trades: looked at {len(snaps)} markets, sent {', '.join(sent) or 'none'}"
            + (f"; held back {'; '.join(held)}" if held else "")
            + f"; cost ${cost:.3f} (today ${spend[day]:.2f}, tokens {usage.get('prompt_tokens')}/{usage.get('completion_tokens')})")

    def grok_trade_lines(self, hist: pd.DataFrame) -> list[str]:
        """Does Grok pay for itself? Its trades' result in dollars vs what the calls cost."""
        g = self.cfg.get("grok_trades") or {}
        if not g.get("enabled"):
            return []
        done = gt.closed_trades(hist)
        per_r = self.balance() * self.cfg["risk"]["risk_per_trade_pct"] / 100
        won = per_r * float(done["result_r"].sum()) if len(done) else 0.0
        spent = self.state.get("grok_spend_total", 0.0)
        status = "⏸️ paused (send /grok on)" if self.state.get("grok_paused") else "▶️ on, every hour"
        return ["⚗️ <b>Grok AI trades</b> (" + status + ")",
                f"• {len(done)} finished: {float(done['result_r'].sum()) if len(done) else 0:+.1f}x risk ≈ ${won:+,.0f}; "
                f"Grok's cost so far ${spent:,.2f} → net <b>${won - spent:+,.2f}</b>",
                "<i>Untested: judge after 50+ trades. It pauses itself if it's clearly losing.</i>"]

    def price_at(self, symbol: str, when: pd.Timestamp) -> float | None:
        """Close of the first hourly candle ending at or after `when` (for scoring Grok's calls)."""
        bars = self.market.bars(symbol, "H1", 400)
        later = bars[bars.index + pd.Timedelta(hours=1) >= when]
        return float(later["close"].iloc[0]) if len(later) else None

    def cmd_grok(self, args=None) -> str:
        """/grok: Grok's trades and daily calls. /grok on | off: start or stop Grok's trade signals."""
        if args and args[0].lower() in ("on", "off"):
            on = args[0].lower() == "on"
            self.state["grok_paused"] = not on
            if on:      # the pause rule counts from here, so a restart gets a fair new run
                self.state["grok_since"] = pd.Timestamp.now(tz="UTC").isoformat()
            log(f"Grok trades switched {'on' if on else 'off'} by you")
            return ("▶️ Grok trade signals are on: Grok looks at your markets every hour." if on else
                    "⏸️ Grok trade signals are off. Trades already sent are still followed. /grok on restarts them.")
        hist = pd.read_csv(HISTORY_FILE) if HISTORY_FILE.exists() else pd.DataFrame(columns=HISTORY_COLUMNS)
        lines = self.grok_trade_lines(hist)
        df = grok.load(GROK_FILE)
        if df.empty:
            return "\n".join(lines) or "🧪 Grok: nothing yet (it needs XAI_API_KEY in .env)."
        last = df[df["time"] == df["time"].max()]
        lines += ["", f"🧪 <b>Grok's latest daily calls</b> ({last['time'].iloc[0].tz_convert(self.tz):%a %d %b %H:%M}, "
                      f"paper only):"]
        lines += [f"• {r.symbol}: {r.call.upper()} ({r.confidence}%) {html.escape(str(r.reason))}" for r in last.itertuples()]
        return "\n".join(lines + [""] + grok.report_lines(df))

    def weekly_report(self):
        now = pd.Timestamp.now(tz=self.tz)
        when = parse_hm(self.bc.get("weekly_report", "20:00"))
        week = f"{now:%G-W%V}"
        if now.weekday() != 6 or (now.hour, now.minute) < (when.hour, when.minute) \
                or self.state.get("last_report") == week:
            return
        self.tg.send(self.cmd_report())
        self.state["last_report"] = week      # only once it has really gone out
        log("sent weekly report")
        try:
            self.queue(f"learn:{week}", self.cmd_learn())
        except Exception as e:
            log(f"weekly lessons skipped: {e}")

    # ---------- learning (forexbot/learning.py, scripts/learn.py, forexbot/review.py) ----------
    def learned(self) -> dict:
        return ln.load(LEARNED_FILE).get("feeds", {})

    def learning_jobs(self):
        """Monthly: start the learning check in the background (it replays every feed since 2019, so it
        takes a while and runs as its own program). Every 10 minutes: tell you when it has finished."""
        if self.cloud or not self.due("learning", 600):
            return
        now = pd.Timestamp.now(tz=self.tz)
        last = self.state.get("learn_started")
        if now.weekday() == 6 and 3 <= now.hour < 5 and (last is None or now - pd.Timestamp(last) > pd.Timedelta(days=27)):
            script = Path(__file__).with_name("learn.py")
            with open(DATA_DIR / "learn.log", "w", encoding="utf-8") as f:
                subprocess.Popen([sys.executable, "-X", "utf8", str(script), "--download"], stdout=f, stderr=subprocess.STDOUT,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.state["learn_started"] = now.isoformat()
            log("monthly learning check started")
        if LEARNED_FILE.exists():
            stamp = ln.load(LEARNED_FILE).get("updated")
            if stamp and stamp != self.state.get("learn_seen"):
                self.state["learn_seen"] = stamp
                self.queue(f"learned:{stamp}", "🧠 <b>Monthly learning check finished.</b>\n" + self.learned_lines(changes_only=True))

    def learned_lines(self, changes_only: bool = False) -> str:
        feeds = self.learned()
        if not feeds:
            return "No learning check has run yet (it runs on the first Sunday night of each month)."
        out = []
        for name, v in feeds.items():
            label = FEED_NAMES.get(name, name)
            changed = v.get("enabled") != v.get("was_enabled")
            if changes_only and not changed and not v.get("enabled"):
                continue
            if "test_all" not in v:
                out.append(f"• {label}: too few trades a year to learn from.")
                continue
            state = "🟢 filter ON" if v["enabled"] else "⚪ no filter"
            out.append(f"• {label}: {state}. On unseen years the trades it would keep averaged {v['test_kept']:+.2f}x risk "
                       f"vs {v['test_all']:+.2f}x for all{'' if v['enabled'] else ' (not a clear, steady improvement)'}.")
            lr = v.get("learned") or {}
            if v["enabled"] and (lr.get("helps") or lr.get("hurts")):
                out.append(f"  Wins came more with: {', '.join(lr.get('helps', []))}; less with: {', '.join(lr.get('hurts', []))}.")
        if changes_only and not out:
            return "Nothing changed: no feed has a learned filter that clearly improves it."
        return "\n".join(out)

    def cmd_learn(self, args=None) -> str:
        text = ["🧠 <b>What the bot has learned</b> (monthly check of every feed since 2019)", self.learned_lines(), ""]
        if self.ensure_mt5():
            from datetime import datetime, timezone
            df = review.closed_trades(self.mt5, datetime(2026, 11, 1, tzinfo=timezone.utc), self.cfg["broker"]["server_time"])
            text += review.lines(self.mt5, df)
        return "\n".join(text)

    def learned_filter(self, src, sym: str, sig) -> tuple[bool, str]:
        """For feeds where the monthly check switched a filter on: keep or hold back this signal."""
        v = self.learned().get(src.name) or {}
        if not v.get("enabled") or not v.get("model"):
            return True, ""
        params = {**self.cfg["strategies"][src.strategy], **src.params}
        tf = params["timeframe"]
        bars = self.market.bars(sym, tf, 1000, confirmed=True)
        i = bars.index.get_indexer([sig.created - pd.Timedelta(minutes=TIMEFRAME_MINUTES[tf])])[0]
        if i < 0:
            return True, ""
        btc = ln.btc_trend(self.market.bars("BTCUSD", "D1", 400, confirmed=True))
        row = ln.features(bars, [i], [sig.direction], pd.DatetimeIndex([sig.created]), btc).iloc[0].to_dict()
        row.update({f"sym_{s}": float(s == sym) for s in src.symbols})
        m = ln.Model(v["model"])
        score = m.score(row)
        why = "; ".join(m.reasons(row))
        return score >= m.cut, f" Learned filter: score {score:.2f} (needs {m.cut:.2f}): {why}."

    def cmd_signals(self, args=None) -> str:
        active = [t for t in self.tracked if t.active and not t.quiet]
        if not active:
            return ("No signals open right now. They're sent automatically: long-term ones a few times a "
                    "month, experimental intraday ones several times a day while markets are active.")
        rows = []
        for t in active:
            spec = self.specs[t.symbol]
            r = self.current_r(t)
            rows.append(f"• {'📅' if t.horizon == 'LONG-TERM' else '⚡'} {t.side.upper()} {t.symbol} @ "
                        f"{spec.fmt(t.entry)} · stop {spec.fmt(t.cur_sl)} · "
                        f"{f'{r:+.1f}x risk' if r is not None else 'price n/a'} · "
                        f"{'placed' if t.status == 'placed' else 'not placed yet'}")
        return "<b>Signals I'm following</b>\n" + "\n".join(rows)

    def cmd_crowd(self, args=None) -> str:
        crowd = fxb.latest()
        rows = [f"• <b>{s}</b>: {html.escape(fxb.describe(crowd[s]))}" for s in self.all_symbols if s in crowd]
        if not rows:
            return "No crowd data yet (recorded hourly from Myfxbook; needs 200+ open positions)."
        return "👥 <b>Retail crowd</b> (Myfxbook)\n" + "\n".join(rows)

    def _headline_text(self, h) -> str:
        tags = ", ".join("all USD markets" if x == "USD" else x for x in h.markets)
        return (f"{'🚨' if h.big else '📰'} <b>{html.escape(h.title)}</b>\n"
                f"{html.escape(h.source)} · {h.time.tz_convert(self.tz):%a %H:%M} · affects {tags}\n"
                + (f"<i>{html.escape(fxn.effect_line(h.title))}</i>\n" if fxn.effect_line(h.title) else "") +
                f"<a href=\"{html.escape(h.link)}\">Read more</a>")

    def cmd_headlines(self, args=None) -> str:
        if not self.headlines:
            self.headlines = hl.fetch_all(self.all_symbols)
        recent = self.headlines[:8]
        if not recent:
            return "No recent headlines about your markets."
        return "📰 <b>Latest headlines</b> (🚨 = big)\n\n" + "\n\n".join(self._headline_text(h) for h in recent)

    def check_headlines(self):
        """Every 10 minutes; push only big, fresh headlines about your markets."""
        if not self.due("headlines", 600):
            return
        self.headlines = hl.fetch_all(self.all_symbols)
        seen = self.state.setdefault("seen_headlines", {})
        first_run = not seen
        now_local = pd.Timestamp.now(tz=self.tz)
        quiet = parse_hm(self.bc["headline_quiet_start"]) <= now_local.time() or \
            now_local.time() < parse_hm(self.bc["headline_quiet_end"])
        pushed = [t for t in self.state.get("pushed_times", []) if time.time() - t < 3600]
        fresh_cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=2)
        for h in reversed(self.headlines):                   # oldest first
            if h.key in seen:
                continue
            seen[h.key] = pd.Timestamp.now(tz="UTC").isoformat()
            if first_run or not h.big or h.time < fresh_cutoff:
                continue
            if quiet and h.source not in hl.ALWAYS_BIG:
                continue
            if len(pushed) >= self.bc["headline_max_per_hour"]:
                continue
            self.tg.send(self._headline_text(h))
            pushed.append(time.time())
            log(f"pushed headline: {h.title[:60]}")
        self.state["pushed_times"] = pushed
        cutoff = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=3)).isoformat()
        self.state["seen_headlines"] = {k: v for k, v in seen.items() if v >= cutoff}

    def record_crowd(self):
        """Hourly Myfxbook snapshot (their API allows ~100 calls a day)."""
        if not self.fxb.configured or not self.due("crowd", 3600):
            return
        try:
            rows = fxb.record(self.fxb.outlook(), self.all_symbols)
            log(f"recorded crowd sentiment for {len(rows)} symbols")
        except Exception as e:
            log(f"Myfxbook unavailable: {e}")

    def cmd_size(self, args) -> str:
        usage = "Use: <code>/size XAUUSD 4105.5 4098</code> (symbol, entry, stop) or <code>/size XAUUSD 4098</code>"
        if len(args) < 2:
            return usage
        sym = args[0].upper()
        if sym not in self.specs:
            return f"I don't know {html.escape(sym)}. Try XAUUSD, EURUSD, GBPUSD, BTCUSD or ETHUSD."
        nums = [float(a) for a in args[1:]]
        risk_pct = self.cfg["risk"]["risk_per_trade_pct"]
        if len(nums) == 1:
            sl = nums[0]
            entry = self.market.price(sym, "buy") if self.market_ready() else None
            if entry is None:
                return "I can't get a price right now, so give the entry too: " + usage
        else:
            entry, sl = nums[0], nums[1]
            risk_pct = nums[2] if len(nums) > 2 else risk_pct
        balance = self.balance()
        spec = self.specs[sym]
        r = position_size(spec, balance, risk_pct, entry, sl)
        side = "BUY" if sl < entry else "SELL"
        lines = [f"<b>{side} {sym}</b>  entry {spec.fmt(entry)}  stop {spec.fmt(sl)} (distance {spec.fmt(r['distance'])})",
                 f"Balance ${balance:,.2f}{' (from config)' if self.cloud else ''}, risk {risk_pct:g}% = ${r['target_usd']:,.2f}"]
        if r["lots"] == 0:
            lines.append(f"❌ Even the smallest size ({spec.volume_min:g} lots) would risk "
                         f"${r['min_lot_risk_usd']:,.2f}, more than you allowed. Use a closer stop or skip it.")
        else:
            lines.append(f"➡️ <b>{r['lots']:g} lots</b> (you'd lose ${r['risk_usd']:,.2f} if the stop is hit)")
            sign = 1 if side == "BUY" else -1
            for k in (1, 2):
                lines.append(f"Target {k}x risk: {spec.fmt(entry + sign * k * r['distance'])}")
        return "\n".join(lines)

    def cmd_news(self, args=None) -> str:
        now = pd.Timestamp.now(tz="UTC")
        ev = relevant(fetch_events(), self.all_symbols, now, now + pd.Timedelta(hours=24),
                      tuple(self.bc["news_impacts"]))
        if not ev:
            return "📰 No big scheduled news for your markets in the next 24 hours."
        rows, explained = [], set()
        for e in ev:
            rows.append(f"• <b>{e.time.tz_convert(self.tz):%a %H:%M}</b> {e.currency} {html.escape(e.title)}"
                        + (f" (forecast {html.escape(e.forecast)})" if e.forecast else ""))
            name = fxn.release_of(e.title) if e.currency in ("USD", "All") else None
            if name and name not in explained:
                explained.add(name)
                sizes = [x for x in (fxn.impact_text(s, e) for s in ("XAUUSD", "XTIUSD", "BTCUSD", "SPX500")) if x]
                rows += [f"   <i>{fxn.RELEASE_NOTES[name]}</i>"] + [f"   <i>{x}.</i>" for x in sizes[:3]]
        return "📰 <b>Big news, next 24 hours</b> (Malaysia time)\n" + "\n".join(rows) + \
               "\n\nAvoid opening intraday trades in the 15 minutes before these."

    def cmd_status(self, args=None) -> str:
        if not self.ensure_mt5():
            return ("I'm running in the cloud, so I can't see your MT5 account. The assistant on your PC "
                    "still warns you about your open trades while your PC is on.")
        from forexbot import mt5_client as m
        acc = self.mt5.account_info()
        start = self.state.get("day_start_equity") or acc.equity
        day_pct = (acc.equity - start) / start * 100 if start else 0
        lines = [f"💼 Balance ${acc.balance:,.2f} · equity ${acc.equity:,.2f}",
                 f"Today: {day_pct:+.2f}% (${acc.equity - start:+,.2f}) · limit -{self.cfg['risk']['daily_loss_limit_pct']:g}%"]
        positions = m.open_positions(self.mt5, list(self.specs))
        lines += [f"• {p.side.upper()} {p.symbol} {p.lots:g} @ {self.specs[p.symbol].fmt(p.open_price)} · "
                  f"SL {self.specs[p.symbol].fmt(p.sl) if p.sl else 'NONE ⚠️'} · ${p.profit:+,.2f}"
                  for p in positions] or ["No open trades."]
        return "\n".join(lines)

    # ---------- messages that must not be lost ----------
    def queue(self, key: str, text: str):
        """Hold a message in the bot's memory until Telegram has really delivered it (flush_outbox).
        For news that happens once (a trade closing), where a Telegram outage would otherwise lose it."""
        box = self.state.setdefault("outbox", [])
        if key not in self.state["sent"] and all(o["key"] != key for o in box):
            box.append({"key": key, "text": text})

    def flush_outbox(self):
        box = self.state.setdefault("outbox", [])
        while box:
            self.tg.send(box[0]["text"])               # raises if Telegram is down: retried next pass
            self.state["sent"][box[0]["key"]] = pd.Timestamp.now(tz="UTC").isoformat()
            log(f"sent {box[0]['key']}")
            box.pop(0)

    # ---------- your MT5 trades (PC only) ----------
    def sync_mt5_trades(self, m, positions, now: pd.Timestamp):
        """Link each MT5 trade to the signal it came from and report the moment one closes, so
        signals you closed yourself stop getting stop updates. The first run links silently and
        settles signals whose trades you'd already closed, from the account history."""
        links = self.state.setdefault("mt5_links", {})      # ticket -> {signal, symbol, side, lots, price}
        first = not self.state.get("mt5_links_ready")
        open_now = {str(p.ticket): p for p in positions}
        by_id = {t.id: t for t in self.tracked}
        for tk, p in open_now.items():
            if tk in links:
                continue
            mine = p.comment.startswith("fxbot ")       # placed by the bot: its comment names the signal
            t = (next((x for x in self.tracked if x.id == p.comment.split()[1]), None) if mine else
                 match_signal(p.symbol, p.side, p.opened, p.open_price, self.tracked))
            links[tk] = {"signal": t.id if t else None, "symbol": p.symbol, "side": p.side, "lots": p.lots,
                         "price": p.open_price}
            if t is not None and t.status == "new":
                t.status, t.placed = "placed", True
            if not first and not mine:
                self.queue(f"link:{tk}", link_message(p.symbol, p.side, p.lots, p.open_price, t,
                                                          self.specs[p.symbol].fmt))
            log(f"MT5 trade {tk} {p.side} {p.symbol} linked to {t.id if t else 'no signal'}")

        gone = [tk for tk in links if tk not in open_now]
        if gone or first:
            oldest = min([pd.Timestamp(t.created) for t in self.tracked if t.active] + [now - pd.Timedelta(days=2)])
            history = m.position_history(self.mt5, list(self.specs), self.cfg["broker"]["server_time"],
                                         oldest.to_pydatetime())
        for tk in gone:
            h = history.get(int(tk))
            if h is None or not h["fully_closed"]:
                continue                                 # history not there yet: try again shortly
            link = links.pop(tk)
            t = by_id.get(link["signal"])
            others = [k for k, v in links.items() if t is not None and v["signal"] == t.id]
            if t is not None:
                # Add this order to what you got from the trade; if you closed any of it yourself, the plan is
                # followed to its own end on paper so the two can be compared in the weekly report.
                spec = self.specs[t.symbol]
                u = t.user or {"profit": 0.0, "lots": 0.0, "by_you": False}
                u["profit"] += h["profit"]
                u["lots"] += h["lots"]
                u["risk_usd"] = u["lots"] * abs(t.entry - t.sl) * spec.money_per_price_unit(1.0, t.entry)
                u["time"], u["price"] = pd.Timestamp(h["closed"]).isoformat(), h["close_price"]
                u["by_you"] = u["by_you"] or h.get("by") == "you"
                t.user = u
            if t is not None and t.active and not others:
                if t.user.get("by_you"):
                    t.placed, t.status = True, "shadow"     # keep following quietly until the plan ends
                    log(f"signal {t.id}: you closed it ({t.user['profit']:+.2f} USD); following the plan to its end")
                else:
                    t.user = None                          # MT5 closed it (stop/target/bot): that IS the plan
                    t.close(h["close_price"], h["closed"], outcome="closed_in_mt5")
            self.queue(f"mt5closed:{tk}", closed_message(h, t, len(others), self.specs[h["symbol"]].fmt))
            log(f"MT5 trade {tk} closed, {h['profit']:+.2f} USD")
            # First target of a two-order trade the bot placed: MT5's own record decides, so the rest goes
            # to breakeven even when the bot's price model missed the touch (2 Dec 2026: ETH lost -$53 so).
            if t is not None and t.auto and others and h["profit"] > 0:
                bad = ex.breakeven(self.mt5, t.id, self.specs[t.symbol].digits)
                self.queue(f"be_mt5:{tk}", f"🤖 <b>First target hit: {t.side.upper()} {t.symbol}</b>. I moved the stop "
                                           f"on the rest to its entry in MT5, so it can't lose."
                           if not bad else f"⚠️ <b>First target hit on {t.symbol}</b>, but I couldn't move the other "
                                           f"order's stop to entry ({html.escape('; '.join(bad))}). Please do it in MT5.")
                log(f"breakeven after MT5 target {tk}: {'; '.join(bad) or 'done'}")

        if first:
            # Signals you'd already closed before this existed: match them to closed trades.
            settled = []
            for h in sorted(history.values(), key=lambda h: h["opened"]):
                if not h["fully_closed"] or str(h["ticket"]) in links or h["closed"] is None:
                    continue
                still_open = {v["signal"] for v in links.values()}
                t = match_signal(h["symbol"], h["side"], h["opened"], h["open_price"],
                                 [x for x in self.tracked if x.id not in still_open])
                if t is not None:
                    t.placed = True
                    t.close(h["close_price"], h["closed"], outcome="closed_in_mt5")
                    settled.append(f"• {h['side'].upper()} {h['symbol']} from {pd.Timestamp(t.created):%d %b}: "
                                   f"closed {self.specs[h['symbol']].fmt(h['close_price'])}, "
                                   f"{'+' if h['profit'] >= 0 else '−'}${abs(h['profit']):,.2f}")
            if settled:
                self.queue(f"mt5sync:{now:%Y%m%d%H%M}", "🔄 <b>Synced with your MT5 history.</b> You'd already "
                           "closed these, so I've stopped following them:\n" + "\n".join(settled))
            self.state["mt5_links_ready"] = True
            log(f"MT5 sync ready: {len(links)} open trade(s) linked, {len(settled)} closed signal(s) settled")

    def monitor(self):
        if not self.ensure_mt5():
            return
        from forexbot import mt5_client as m
        acc = self.mt5.account_info()
        now = pd.Timestamp.now(tz="UTC")
        day = str(trading_day(now))
        if self.state["day"] != day:
            self.state["day"], self.state["day_start_equity"] = day, acc.equity
        positions = [p for p in m.open_positions(self.mt5, list(self.specs), self.cfg["broker"]["server_time"])
                     if p.symbol in self.specs]
        self.sync_mt5_trades(m, positions, now)
        init = self.state["initial_sl"]
        for p in positions:
            if p.sl and str(p.ticket) not in init:
                init[str(p.ticket)] = p.sl
        self.state["initial_sl"] = {t: v for t, v in init.items() if t in {str(p.ticket) for p in positions}}
        spikes = {s: m.candle_spike(self.mt5, self.names[s]) for s in {p.symbol for p in positions} if s in self.names}
        try:
            events = fetch_events()
        except Exception as e:
            log(f"news feed unavailable: {e}")
            events = []
        ctx = MonitorContext(
            now=now, specs=self.specs, events=events,
            initial_sl={int(k): v for k, v in self.state["initial_sl"].items()},
            equity=acc.equity, day_start_equity=self.state["day_start_equity"], spikes=spikes,
            news_minutes=self.bc["news_warning_minutes"], breakeven_at_r=self.bc["breakeven_at_r"],
            spike_multiple=self.bc["spike_multiple"], daily_warn_pct=self.bc["daily_warn_pct"],
            daily_limit_pct=self.cfg["risk"]["daily_loss_limit_pct"], local_tz=self.tz,
        )
        for a in check_positions(positions, ctx):
            self.send_once(a.key, a.text)

    # ---------- signals ----------
    def scan_signals(self):
        """Every few seconds (once a minute in the cloud): for every feed, look at newly closed
        candles only, so a signal goes out within seconds of its candle closing."""
        if not self.sources or not self.due("scan", self.every["scan"]) or not self.market_ready():
            return
        now = pd.Timestamp.now(tz="UTC")
        events = []
        try:
            events = fetch_events()
        except Exception:
            pass
        self.recheck_candles(events)
        for src in self.sources:
            params = {**self.cfg["strategies"][src.strategy], **src.params}
            tf = params["timeframe"]
            expected = last_close_time(tf, now)
            slow = tf in ("H4", "D1")
            paused = self.feed_paused(src)
            for sym in src.symbols:
                key = f"{src.name}:{sym}"
                seen = self.state["last_signal_bar"].get(key)
                if seen and pd.Timestamp(seen) >= expected:
                    continue                      # nothing new has closed yet
                if sym not in CRYPTO and not fx_market_open(now) and seen:
                    continue                      # forex/gold closed for the weekend
                try:
                    # Intraday strategies need ~2 weeks of candles for their daily-range filter.
                    count = params.get("lookback_bars", 150 if tf == "D1" else 2000)
                    bars = self.market.bars(sym, tf, count, confirmed=True)
                except FeedError as e:
                    log(f"prices unavailable for {sym} {tf}: {e}")
                    continue
                if len(bars) < 60:
                    continue
                last_close = bars.index[-1] + pd.Timedelta(minutes=TIMEFRAME_MINUTES[tf])
                if seen and last_close <= pd.Timestamp(seen):
                    continue                      # the new candle isn't confirmed yet: look again shortly
                after = pd.Timestamp(seen) if seen else bars.index[-1]   # first run: latest candle only
                if not seen and src.strategy == "chart_patterns":
                    self.state["last_signal_bar"][key] = last_close.isoformat()
                    continue                      # a new pattern feed starts with the next candle, not an old one
                fresh = [s for s in new_signals(src, bars, sym, params, self.specs[sym], after)
                         if tf == "D1" or now - s.created <= pd.Timedelta(minutes=max(TIMEFRAME_MINUTES[tf], 30))]
                if slow:
                    self.note_candle(src, sym, params, bars, fresh)
                if paused:
                    fresh = []
                groups: dict = {}
                for s in fresh:                       # linked buy/sell pairs go out as one message
                    groups.setdefault(s.oco_group or id(s), []).append(s)
                for sigs in groups.values():
                    for sig in sigs:
                        if src.horizon == "LONG-TERM":   # an opposite trend signal ends the old trade
                            for t in self.tracked:   # only this feed's own trades: a 4-hour sell must
                                if t.source != src.name:   # not close a daily trend trade
                                    continue
                                alert = reversal_alert(t, sig, self.specs[sym])
                                if alert and alert[0] not in self.state["sent"]:
                                    self.send_once(alert[0], self.manage(t, *alert))
                    # One trade per coin per feed, as in the backtest: a repeat signal in the same
                    # direction while the first is still open is not part of the tested plan.
                    if any(t.active and t.source == src.name and t.symbol == sym and t.side == sigs[0].side
                           for t in self.tracked):
                        log(f"repeat {sigs[0].side} {sym} {src.name} not sent: one is already open")
                        continue
                    if src.news_hold_minutes:
                        w = pd.Timedelta(minutes=src.news_hold_minutes)
                        near = relevant(events, [sym], now - w, now + w)
                        if near:
                            log(f"{src.name} {sym} {sigs[0].side} held back: {near[0].title} within {src.news_hold_minutes} min")
                            continue
                    if len(sigs) == 1:
                        keep, note = self.learned_filter(src, sym, sigs[0])
                        if not keep:
                            log(f"{src.name} {sym} {sigs[0].side} held back by the learned filter:{note}")
                            continue
                        if note:
                            sigs = [replace(sigs[0], reason=sigs[0].reason + note)]
                    self.send_signals(src, sym, sigs, events)
                self.state["last_signal_bar"][key] = last_close.isoformat()

    def note_candle(self, src: Source, sym: str, params: dict, bars: pd.DataFrame, fresh: list):
        """Write down which candle a slow feed decided on, so it can be checked again later (and so a
        missing signal can always be explained from the log)."""
        t, c = bars.index[-1], float(bars["close"].iloc[-1])
        sides = "/".join(s.side for s in fresh) or "none"
        self.state.setdefault("decided", {})[f"{src.name}:{sym}"] = {
            "t": t.isoformat(), "close": c, "at": pd.Timestamp.now(tz="UTC").isoformat(), "checks": 0}
        if src.strategy == "daily_trend":
            n = params["entry_days"]
            hi, lo = bars["high"].iloc[-n - 1:-1].max(), bars["low"].iloc[-n - 1:-1].min()
            when = f"{t + pd.Timedelta(days=1):%d %b}" if params["timeframe"] == "D1" else f"{t:%d %b %H:%M} UTC"
            log(f"trend check {src.name} {sym} {when}: close {c:g}, {n}-candle low {lo:g} high {hi:g} -> {sides}")
        elif fresh:
            log(f"pattern check {src.name} {sym} {t:%d %b %H:%M}: {sides}")

    def recheck_candles(self, events: list):
        """10 and 60 minutes after a daily/4-hour decision, read that candle again. If the broker's final
        close is different, decide again: send a signal that was missed, withdraw one that was wrong."""
        now = pd.Timestamp.now(tz="UTC")
        srcs = {s.name: s for s in self.sources}
        for key, d in list(self.state.get("decided", {}).items()):
            due = [10, 60]
            if d["checks"] >= len(due) or now - pd.Timestamp(d["at"]) < pd.Timedelta(minutes=due[d["checks"]]):
                continue
            name, sym = key.split(":")
            src = srcs.get(name)
            if src is None or sym not in self.specs:
                del self.state["decided"][key]
                continue
            params = {**self.cfg["strategies"][src.strategy], **src.params}
            tf = params["timeframe"]
            try:
                bars = self.market.bars(sym, tf, params.get("lookback_bars", 150 if tf == "D1" else 2000), confirmed=True)
            except FeedError:
                continue
            t = pd.Timestamp(d["t"])
            d["checks"] += 1
            if t not in bars.index:
                continue
            c = float(bars["close"].loc[t])
            if abs(c / d["close"] - 1) < 1e-5:
                continue
            log(f"candle corrected {key} {t:%d %b %H:%M}: close was {d['close']:g}, is {c:g}; deciding again")
            d["close"] = c
            end = t + pd.Timedelta(minutes=TIMEFRAME_MINUTES[tf])
            right = [s for s in new_signals(src, bars.loc[:t], sym, params, self.specs[sym], t) if s.created == end]
            sent = [x for x in self.tracked if x.source == name and x.symbol == sym and pd.Timestamp(x.created) == end]
            for x in sent:
                if x.active and not any(s.side == x.side for s in right):
                    self.queue(f"wrong:{x.id}", f"⚠️ <b>Correction: ignore my {x.side.upper()} {x.symbol} signal</b> "
                               f"(entry {self.specs[sym].fmt(x.entry)}).\nElev8's final candle closed at "
                               f"{self.specs[sym].fmt(c)}, so the rule wasn't met. If you placed it, it isn't a tested trade.")
                    log(f"signal {x.id} withdrawn")
            for s in right:
                busy = any(x.active and x.source == name and x.symbol == sym and x.side == s.side for x in self.tracked)
                if not busy and not self.feed_paused(src):
                    self.send_signals(src, sym, [s], events)

    def feed_paused(self, src: Source) -> bool:
        """Chart-pattern feeds pause themselves once their live results are clearly losing."""
        if src.name in self.state.get("paused_feeds", []):
            return True
        if not src.pause_after or not self.due(f"pause:{src.name}", 600):
            return False
        hist = pd.read_csv(HISTORY_FILE) if HISTORY_FILE.exists() else pd.DataFrame(columns=HISTORY_COLUMNS)
        done = gt.closed_trades(hist, self.state.get("feed_since", {}).get(src.name), src.name)
        if len(done) < src.pause_after or done["result_r"].mean() >= src.pause_below_r:
            return False
        self.state.setdefault("paused_feeds", []).append(src.name)
        self.queue(f"paused:{src.name}:{len(done)}", f"⏸️ <b>{src.name} paused.</b> {len(done)} finished trades average "
                   f"{done['result_r'].mean():+.2f}x risk, so it's losing. Open ones are still followed. "
                   f"<code>/patterns on</code> restarts it.")
        log(f"{src.name} paused after {len(done)} trades")
        return True

    def cmd_patterns(self, args=None) -> str:
        """/patterns: patterns completed lately on every market (information). on | off: the signals."""
        feeds = [s for s in self.sources if s.strategy == "chart_patterns"]
        if args and args[0].lower() in ("on", "off"):
            on, paused = args[0].lower() == "on", set(self.state.get("paused_feeds", []))
            names = {s.name for s in feeds}
            self.state["paused_feeds"] = sorted(paused - names if on else paused | names)
            if on:
                self.state.setdefault("feed_since", {}).update({n: pd.Timestamp.now(tz="UTC").isoformat() for n in names})
            log(f"pattern signals switched {'on' if on else 'off'} by you")
            return "▶️ Chart-pattern signals are on." if on else "⏸️ Chart-pattern signals are off."
        if not feeds or not self.market_ready():
            return "Chart patterns need MT5 prices, which aren't available right now."
        stats, rows = cp.stats(), []
        for sym in feeds[0].symbols:
            for tf, look, lately in (("D1", 500, 3), ("H4", 1000, 6)):
                try:
                    bars = self.market.bars(sym, tf, look, confirmed=True)
                except FeedError:
                    continue
                if len(bars) < 100:
                    continue
                f = cp.find(bars)
                f = f[(f.i >= len(bars) - lately) & f.name.isin(cp.CLASSIC + cp.PRICE_ACTION + cp.HARMONIC)]
                for r in f.to_dict("records"):
                    st = stats.get(f"{r['name']}:{tf}", {})
                    label = cp.LABELS[r["name"]][0 if r["side"] == "buy" else 1]
                    mark = "🟢" if r["side"] == "buy" else "🔴"
                    tested = f" · tested {st['avg']:+.2f}x risk over {st['n']} trades" if st else ""
                    rows.append(f"{mark} {fxn.NAMES.get(sym, sym)} {tf}: {label}{tested}")
        head = "📐 <b>Chart patterns completed lately</b> (information, not signals)\n"
        if not rows:
            return head + "None on the daily or 4-hour charts."
        return head + "\n".join(rows[:30]) + ("\n\n<i>x risk = average result per trade 2019-2026 after costs. Below 0 "
                                                "lost money. None of the 127 pattern tests passed.</i>")

    def news_reaction(self):
        """15 minutes after a big release: how far your markets moved, against what is typical."""
        if self.cloud or not self.due("news_reaction", 30) or not self.market_ready():
            return
        now = pd.Timestamp.now(tz="UTC")
        try:
            events = fetch_events()
        except Exception:
            return
        m = pd.Timedelta(minutes=1)
        past = [e for e in relevant(events, self.all_symbols, now - 25 * m, now - 16 * m, tuple(self.bc["news_impacts"]))]
        for when in sorted({e.time for e in past}):
            key = f"reaction:{when:%Y%m%d%H%M}"
            group = [e for e in past if e.time == when]
            if key in self.state["sent"]:
                continue
            moves = {}
            for s in self.all_symbols:
                if s not in self.specs or not relevant(group, [s], when, when + m, tuple(self.bc["news_impacts"])):
                    continue
                try:
                    b = self.market.bars(s, "M5", 12)
                except FeedError:
                    continue
                b = b[(b.index >= when) & (b.index < when + 15 * m)]
                if len(b) == 3:
                    moves[s] = (float(b["close"].iloc[-1]) / float(b["open"].iloc[0]) - 1) * 100
            if moves:
                titles = " / ".join(dict.fromkeys(f"{e.currency} {html.escape(e.title)}" for e in group))
                note = next((fxn.RELEASE_NOTES[r] for r in (fxn.release_of(e.title) for e in group) if r), "")
                self.send_once(key, f"📰 <b>15 minutes after: {titles}</b>\n" + "\n".join(fxn.reaction_lines(group, moves))
                               + (f"\n\n{note}" if note else "")
                               + "\n<i>Information, not a signal. In testing, trading this first move either way lost money.</i>")

    def send_signals(self, src: Source, sym: str, sigs: list, events: list):
        """One message (a linked buy/sell pair counts as one) with Placed/Skipped buttons, then follow it."""
        crowd = fxb.latest().get(sym)
        crowd = fxb.describe(crowd) if crowd else None
        args = (src, self.specs[sym], self.balance(), self.cfg["risk"]["risk_per_trade_pct"], events, self.tz, crowd)
        now = pd.Timestamp.now(tz="UTC")
        net, items = fxn.lean(sym, self.headlines, now)
        head = fxn.lean_text(sym, sigs[0].side, self.headlines, now) if len(sigs) == 1 and items else None
        text = format_pair(sigs, *args) if len(sigs) == 2 else format_signal(sigs[0], *args, headlines=head)
        new = [track(s, src) for s in sigs]
        ids = ",".join(t.id for t in new)
        self.tg.send(text, buttons=copy_buttons(text)
                     + [[("✅ Place trade", f"place:{ids}"), ("❌ Skip trade", f"skip:{ids}")]])
        self.tracked += new                   # only after Telegram has it
        log(f"signal sent {ids} {src.name} {sym} {'/'.join(s.side for s in sigs)}")
        if self.auto_window() and not src.experimental and not self.cloud:
            try:
                self.queue(f"auto:{ids}", "😴 <b>Auto-placed while you sleep</b>\n" + self.execute(new))
            except Exception as e:
                self.queue(f"auto:{ids}", f"⚠️ Auto-place didn't work ({html.escape(str(e))}). Tap Place trade if you want it.")
                log(f"auto-place {ids} failed: {e}")
        pd.DataFrame([{"id": t.id, "source": src.name, "symbol": sym, "side": t.side, "sent": now.isoformat(),
                       "lean": net, "headlines": len(items), "why": s.reason[:80]} for t, s in zip(new, sigs)]).to_csv(
            LEAN_FILE, mode="a", header=not LEAN_FILE.exists(), index=False)

    def follow_signals(self):
        """Update open signals: every few seconds on a PC with MT5 (cloud: intraday every 5 min,
        long-term hourly)."""
        if not self.due("follow", self.every["follow"]) or not self.market_ready():
            return
        now = pd.Timestamp.now(tz="UTC")
        checked = self.state.setdefault("last_checked", {})
        for t in [t for t in self.tracked if t.active]:
            intraday = t.horizon == "INTRADAY"
            if time.time() - checked.get(t.id, 0) < self.every["intraday" if intraday else "longterm"]:
                continue
            created = pd.Timestamp(t.created)
            try:
                if intraday:
                    # 5-minute candles: finer than the 15-minute signal candles, so it's clearer
                    # whether the stop or the target came first.
                    slow = t.signal and t.signal.get("close_by") and \
                        pd.Timestamp(t.signal["close_by"]) - created > pd.Timedelta(days=3)
                    step, tf, most = (3600, "H1", 5000) if slow else (300, "M5", 1000)
                    n = int((now - created).total_seconds() // step) + 3
                    bars = self.market.bars(t.symbol, tf, min(max(n, 4), most))
                    bars = bars[bars.index >= created]
                    was_filled = t.fill_notified
                    alerts = follow_replay(t, bars, self.cost(t.symbol, t.entry), self.specs[t.symbol], now,
                                           doubt=self.market.doubt(t.symbol, t.entry))
                    if t.fill_notified and not was_filled:
                        alerts += cancel_sibling(t, self.tracked, self.specs[t.symbol], now)
                else:
                    n = int((now - created).total_seconds() // 3600) + 3
                    bars = self.market.bars(t.symbol, "H1", min(max(n, 4), 5000))
                    price = self.market.price(t.symbol, t.side)
                    if price is None:
                        continue
                    alerts = follow(t, bars[bars.index >= created], price, self.specs[t.symbol])
            except (FeedError, KeyError) as e:          # one market's problem must not stop the others
                log(f"follow-up skipped for {t.symbol}: {e!r}")
                continue
            checked[t.id] = time.time()
            for key, text in alerts:
                if key not in self.state["sent"]:
                    text = self.manage(t, key, text)
                # Anything that may leave a live trade open gets a way to tell me it's over.
                live = t.active and key.split(":")[0] in ("filled", "maybe", "exit", "loss", "trail")
                self.send_once(key, text, copy_buttons(text)
                               + ([[("🏁 It's closed in MT5", f"closed:{t.id}")]] if live else []) or None)
        self.state["last_checked"] = {k: v for k, v in checked.items() if any(t.id == k for t in self.tracked)}

    def morning_brief(self):
        now = pd.Timestamp.now(tz=self.tz)
        if now.weekday() >= 5 or self.state.get("last_brief") == str(now.date()):
            return
        t = parse_hm(self.bc["morning_brief"])
        if (now.hour, now.minute) < (t.hour, t.minute):
            return
        self.tg.send(f"☀️ <b>Good morning. {now:%A %d %b}</b>\n\n" + self.cmd_news()
                     + f"\n\nRules: risk {self.cfg['risk']['risk_per_trade_pct']:g}% per trade, always set "
                       f"a stop loss, stop for the day at -{self.cfg['risk']['daily_loss_limit_pct']:g}%.")
        self.state["last_brief"] = str(now.date())  # only once it has really gone out
        log("sent morning brief")
        try:                                        # the market briefing follows; it waits in the outbox
            self.queue(f"markets:{now.date()}", self.cmd_markets())   # if Telegram hiccups
        except Exception as e:
            log(f"market briefing skipped: {e}")

    def cmd_markets(self, args=None) -> str:
        """For each market the bot trades: trend and the price that would trigger its next signal."""
        if not self.market_ready():
            return "Prices unavailable right now."
        traded = [s for src in self.sources if src.strategy == "daily_trend" for s in src.symbols]
        lines = []
        for sym in dict.fromkeys(s for s in traded if s in self.specs):
            src = next(x for x in self.sources if sym in x.symbols)
            days = {**self.cfg["strategies"]["daily_trend"], **src.params}["entry_days"]
            try:
                line = market_line(sym, self.market.bars(sym, "D1", 160), self.specs[sym], days)
            except FeedError:
                line = None
            if line:
                lines.append(line)
        return briefing(lines) if lines else "Prices unavailable right now."

    # ---------- main loop ----------
    def guarded(self, name: str, job, *args) -> bool:
        """Run one job; a failure (e.g. Telegram down) is logged and the other jobs still run,
        so a Telegram outage can't stop the bot watching prices and your MT5 trades. Messages
        that couldn't be sent are retried on a later pass (they're only marked sent on success).
        The same error is logged at most every 10 minutes."""
        try:
            job(*args)
            return True
        except KeyboardInterrupt:
            raise
        except Exception as e:
            # A website or the internet being slow is normal and fixes itself: one short line, no traceback.
            net = isinstance(e, NETWORK_ERRORS)      # incl. a website refusing (e.g. Grok: 402 credit used up)
            text = f"{e}" if isinstance(e, TelegramError) else (
                f"{type(e).__name__}: {e}" if net else traceback.format_exc())
            last = self._errors.get(name)
            if last is None or last[0] != text or time.time() - last[1] > 600:
                self._errors[name] = (text, time.time())
                log(f"{name}: telegram error: {text}" if isinstance(e, TelegramError) else
                    f"{name}: network or website problem ({text}); will try again" if net else f"{name}: error:\n{text}")
            return False

    def step(self, wait: int):
        if self.monitor_only:
            self.guarded("monitor", self.monitor)
            time.sleep(wait)
            return
        if not self.guarded("commands", self.handle_updates, wait):
            time.sleep(wait)                     # Telegram didn't wait for us: keep the pace
        for name, job in (("crowd", self.record_crowd), ("headlines", self.check_headlines),
                          ("signals", self.scan_signals), ("follow-ups", self.follow_signals),
                          ("news-reaction", self.news_reaction), ("prop", self.prop_watch),
                          ("mt5", None if self.cloud else self.monitor), ("outbox", self.flush_outbox),
                          ("brief", self.morning_brief), ("grok", self.grok_daily), ("grok-trades", self.grok_trades),
                          ("report", self.weekly_report), ("learning", self.learning_jobs), ("history", self.save_history)):
            if job is not None:
                self.guarded(name, job)

    def run(self, minutes: float | None = None):
        mode = "cloud" if self.cloud else "PC (trade monitor only)" if self.monitor_only else "PC"
        log(f"assistant starting ({mode})")
        if not self.cloud:
            self.ensure_mt5()
        if not self.cloud and not self.monitor_only:
            try:
                self.tg.send("🤖 <b>Assistant is running.</b> Signals arrive automatically. Send /help for commands.")
            except TelegramError as e:
                log(f"start-up message not sent ({e}); carrying on")
        stop_at = time.time() + minutes * 60 if minutes else None
        while stop_at is None or time.time() < stop_at:
            wait = self.every["loop"]
            if stop_at:
                wait = int(max(1, min(wait, stop_at - time.time())))
            try:
                self.step(wait)
            except TelegramError as e:
                log(f"telegram error: {e}")
                time.sleep(10)
            except KeyboardInterrupt:
                raise
            except Exception:
                log("error:\n" + traceback.format_exc())
                time.sleep(10)
            finally:
                self._save_state()
        log("shift finished")


def single_instance(name: str):
    """Hold an exclusive lock while this copy runs (Windows). None if another copy has it."""
    if sys.platform != "win32":
        return True
    import msvcrt
    f = open(DATA_DIR / f"{name}.lock", "w")
    try:
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        f.close()
        return None
    return f


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", action="store_true", help="use free web APIs instead of MT5")
    ap.add_argument("--monitor-only", action="store_true", help="only watch your MT5 trades")
    ap.add_argument("--minutes", type=float, help="stop after this many minutes")
    args = ap.parse_args()
    lock = single_instance("monitor" if args.monitor_only else "bot")
    if lock is None:
        log("Another copy of the bot is already running, so this one is closing.")
        return 3            # Start Bot.bat stops its restart loop on this code
    try:
        Bot(load_config(), cloud=args.cloud, monitor_only=args.monitor_only).run(args.minutes)
    except KeyboardInterrupt:
        log("stopped")
    except TelegramError as e:
        log(f"Problem: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
