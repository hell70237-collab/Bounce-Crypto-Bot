#!/usr/bin/env python3
"""Bounce bot: paper trading on Deribit TESTNET + Discord. Standard library only.

One rule (see strategy.py): buy BTC, ETH or SOL after a sharp 4-hour drop (at least 4x the normal move), hoping for a bounce.

Commands:  python bot.py run [coin]        normal cycle (used by the schedule, every 15 minutes)
           python bot.py test [coin]       check keys, instruments, data and Discord. No orders
           python bot.py testtrade [coin]  open and close the smallest long on the testnet
           python bot.py signal [coin]     show the current drop size for each coin. No orders
           python bot.py diag [coin]       instrument details and order book depth. No orders
           python bot.py report            results so far
           python bot.py close [coin]      close the bot's position now
[coin] = all (default), or btc / eth / sol
"""
import csv
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import strategy as S
from sim_ranges import LUCK, RANGE
from broker_deribit import ApiError, Deribit


def env(name, default):
    return os.environ.get(name, "").strip() or default


TRADE_USD = float(env("TRADE_USD", "100"))              # exposure per trade, in dollars
MAX_LOSS_USD = float(env("MAX_TOTAL_LOSS_USD", "30"))   # per coin: stop opening new trades below this total
MAX_DELAY_MIN = int(env("MAX_ENTRY_DELAY_MIN", "30"))   # a signal older than this is skipped (backtest: 30 min costs ~25% of the edge)
HOLD_HOURS = float(env("HOLD_HOURS", "4"))              # time exit (the backtest's best: 4h; 12h is the other idea)
Z_MIN = float(env("Z_MIN", "4"))                        # how extreme a drop must be
ENABLED = env("TRADING_ENABLED", "true").lower() == "true"
ONLY = env("STRATEGIES", "all")
STATE = Path(env("STATE_FILE", "state.json"))
TRADES = Path(env("TRADES_FILE", "trades.csv"))
SHADOW = Path(env("SHADOW_FILE", "shadow_trades.csv"))
BOT_NAME = env("BOT_NAME", "Sakana_Kutetsu")
TEST_START = env("TEST_START", "")                      # optional YYYY-MM-DD: day the paper test began (default: first closed trade)
PASS_12M, DROP_12M, PASS_24M, DD_LIMIT, ONE_TRADE_LIMIT = 30.0, 0.0, 45.0, -48.0, -20.0   # per $100 trade, see README
HOLD_BARS = int(round(HOLD_HOURS * 3600 / S.BAR))
COLS = ["strategy", "instrument", "signal_utc", "side", "closed_utc", "entry", "exit", "size_usd", "fees_usd",
        "net_pnl_usd", "reason", "z", "delay_min", "slip_pct"]
SHADOW_COLS = ["variant", "coin", "entry_utc", "exit_utc", "entry", "exit", "reason", "z", "net_pct"]
VARIANTS = {"A_4h": 16, "B_12h": 48}                    # the shadow ledger tracks both, whatever the bot trades
COLORS = {"open_long": 0x3498DB, "win": 0x2ECC71, "loss": 0xE74C3C, "none": 0x95A5A6, "warn": 0xF1C40F,
          "error": 0xC0392B, "ok": 0x2ECC71, "info": 0x5865F2, "signal": 0xE67E22}
ROOT = {}


# ------------------------------------------------------------------ Discord
def notify(text="", kind="info", title=None, fields=None):
    print(f"[{kind}] {title or ''} {text}" + "".join(f"\n  {n}: {v}" for n, v, _ in (fields or [])))
    url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not url:
        print("(no DISCORD_WEBHOOK_URL set)")
        return False
    embed = {"color": COLORS[kind], "timestamp": datetime.now(timezone.utc).isoformat(),
             "footer": {"text": f"{BOT_NAME} · Bounce bot · Deribit TESTNET · paper money"}}
    if title:
        embed["title"] = title[:250]
    if text:
        embed["description"] = text[:3500]
    if fields:
        embed["fields"] = [{"name": n[:250], "value": (str(v) or "-")[:1000], "inline": i} for n, v, i in fields][:20]
    body = json.dumps({"username": BOT_NAME, "embeds": [embed], "allowed_mentions": {"parse": []}}).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "bounce-paper-bot/1.0")
    try:
        urllib.request.urlopen(req, timeout=20).close()
        return True
    except Exception as e:                     # a Discord problem must never stop trade management
        print(f"Discord failed: {type(e).__name__}")
        return False


def money(x):
    return f"{'+' if x >= 0 else '-'}${abs(x):,.2f}"


def px(p):
    return f"{p:,.2f}" if p >= 100 else f"{p:.4f}" if p >= 1 else f"{p:.6f}"


def ny_time(dt):
    return f"{dt.astimezone(S.NY):%a %d %b, %H:%M} New York (<t:{int(dt.timestamp())}:R>)"


def held_for(seconds):
    m = int(seconds // 60)
    return f"{m // 60}h {m % 60}m"


# ------------------------------------------------------------------ state
def new_state():
    return {"trade": None, "last_checked": "", "total_pnl": 0.0, "closed": 0, "alerts": {}, "wins": 0}


def load_state():
    base = {"version": 1, "strategies": {}, "shadow": {"start": "", "seen": []}, "last_daily": "", "last_weekly": "",
            "last_shadow": ""}
    if not STATE.exists():
        return base
    return {**base, **json.loads(STATE.read_text())}


def save_state(state):
    STATE.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def checkpoint():
    save_state(ROOT["state"])


def sstate(state, st):
    return state["strategies"].setdefault(st.key, new_state())


def once(ss, key, now, text, title="⚠️ Heads up"):
    """Send a warning at most once per New York day."""
    today = str(now.astimezone(S.NY).date())
    if ss["alerts"].get(key) != today and notify(text, "warn", title):
        ss["alerts"][key] = today


# ------------------------------------------------------------------ trade bookkeeping
def tag(sig):
    return sig.strftime("%Y%m%dT%H%M")


def label(st, sig, kind):
    return f"{st.prefix}-{tag(sig)}-{kind}"


def sig_time(t):
    return datetime.fromisoformat(t["sig"])


def average(st, fills):
    amount = sum(f["amount"] for f in fills)
    if st.linear:
        return amount, sum(f["amount"] * f["price"] for f in fills) / amount
    return amount, amount / sum(f["amount"] / f["price"] for f in fills)


def notional(st, amount, price):
    return amount * price if st.linear else amount


def new_trade(ev, now):
    close = ev["start"] + timedelta(seconds=S.BAR)
    return {"sig": ev["start"].isoformat(), "z": round(ev["z"], 3), "u": ev["u"], "signal_close": ev["close"], "entry": None,
            "amount": None, "reason": "", "opened": (now - timedelta(minutes=2)).isoformat(),
            "exit_at": (close + timedelta(hours=HOLD_HOURS)).isoformat(),
            "delay_min": round((now - close).total_seconds() / 60, 1)}


def trade_fills(api, st, t):
    return api.fills(st.instrument, datetime.fromisoformat(t["opened"]))


def entry_fills(st, fills, t):
    return [f for f in fills if f["label"] == label(st, sig_time(t), "in")]


def set_entry(st, t, fills):
    t["amount"], t["entry"] = average(st, fills)
    t["stop"], t["target"] = S.levels(t["entry"], t["u"])


def cancel_exits(api, st):
    for o in api.open_orders(st.instrument):
        if o["label"].startswith(st.prefix):
            api.cancel(o["id"])


def finish(api, st, ss, now):
    """Position is gone: work out the result, log it, tell Discord."""
    t = ss["trade"]
    fills = trade_fills(api, st, t)
    ins = entry_fills(st, fills, t)
    outs = [f for f in fills if f["side"] == "sell" and ins and f["time"] >= ins[0]["time"]]
    if not outs:
        if not t.get("gone"):                    # the trade list can lag a little: look again next run
            t["gone"] = True
            notify(f"{st.label} · trade {t['sig']}: position is closed, waiting for the exit record.", "warn",
                   "⏳ Waiting for exit record")
        else:
            notify(f"{st.label} · trade {t['sig']}: position is closed but I found no exit record. Check Deribit. Cleared.",
                   "error", "❗ Exit record missing")
            ss["trade"] = None
        return
    amount, entry = average(st, ins)
    _, exit_price = average(st, outs)
    if st.linear:
        gross = sum(f["amount"] * (f["price"] - entry) for f in outs)
    else:
        gross = sum(f["amount"] * (f["price"] / entry - 1) for f in outs)
    fees = sum(f["fee_usd"] for f in ins + outs)
    pnl = gross - fees
    reason = t["reason"] or ("target order" if gross > 0 else "stop order")
    move = (exit_price / entry - 1) * 100
    held = held_for((outs[-1]["time"] - ins[0]["time"]) / 1000)
    size = notional(st, amount, entry)
    slip = (entry / t["signal_close"] - 1) * 100
    ss["total_pnl"] = round(ss["total_pnl"] + pnl, 4)
    ss["closed"] += 1
    ss["wins"] += pnl > 0
    ss["trade"] = None
    new = not TRADES.exists()
    with TRADES.open("a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(COLS)
        w.writerow([st.key, st.instrument, t["sig"], "long", now.isoformat(timespec="seconds"), round(entry, 8),
                    round(exit_price, 8), round(size, 2), round(fees, 4), round(pnl, 4), reason, t["z"], t["delay_min"],
                    round(slip, 4)])
    n = ss["closed"]
    notify(f"{st.instrument} · **{money(pnl)}** after fees ({move:+.2f}% price move)", "win" if pnl > 0 else "loss",
           f"{'✅' if pnl > 0 else '❌'} LONG closed · {st.label} · {reason}",
           [("Entry", px(entry), True), ("Exit", px(exit_price), True), ("Size", f"${size:,.0f}", True),
            ("Gross", money(gross), True), ("Fees", money(-fees), True), ("Held", held, True),
            ("Entered after signal", f"{t['delay_min']:g} min · {slip:+.2f}% vs signal close", True),
            ("Coin total", money(ss["total_pnl"]), True),
            ("Record", f"{ss['wins']}W / {n - ss['wins']}L ({ss['wins'] / n:.0%})", True),
            ("Note", "Funding fees are not included", True)])


def close_now(api, st, ss, reason, now):
    t = ss["trade"]
    t["reason"] = reason
    cancel_exits(api, st)
    pos = api.position(st.instrument)
    if pos > 0:
        # reduce-only: the exchange never lets this grow or flip the position
        api.market(st.instrument, "sell", t["amount"] or abs(pos), label(st, sig_time(t), "out"), reduce_only=True)
        if api.position(st.instrument):
            notify(f"{st.label}: exit order is not fully filled yet. I will check again next run.", "warn",
                   "⚠️ Exit not complete")
            return
    finish(api, st, ss, now)


def protect(api, st, ss, now):
    """Make sure the stop and target orders are waiting on the exchange."""
    t = ss["trade"]
    have = {o["label"] for o in api.open_orders(st.instrument)}
    placed = []
    for kind, price in (("stop", t["stop"]), ("take", t["target"])):
        if label(st, sig_time(t), kind) in have:
            continue
        try:
            api.exit_order(st.instrument, kind, "sell", t["amount"], price, label(st, sig_time(t), kind))
            placed.append(f"{'stop' if kind == 'stop' else 'target'} {px(price)}")
        except ApiError as e:
            if kind == "stop":                   # never hold a position without a stop
                notify(f"{st.label}: stop order was not accepted ({e}). Closing the position.", "error", "❗ Stop rejected")
                return close_now(api, st, ss, "stop order failed", now)
            notify(f"{st.label}: target order was not accepted ({e}). I will watch the target myself.", "warn",
                   "⚠️ Target rejected")
    if placed:
        notify(f"{st.label}: waiting on Deribit: " + ", ".join(placed), "info", "🛡️ Protection set")


def manage(api, st, ss, now):
    t = ss["trade"]
    pos = api.position(st.instrument)
    if t["entry"] is None:
        ins = entry_fills(st, trade_fills(api, st, t), t)
        if not ins:
            if pos:
                once(ss, "norecord", now, f"{st.label}: there is a position but no entry record yet. Check Deribit.")
            else:
                notify(f"{st.label}: entry for {t['sig']} never filled. Cleared.", "warn", "⚠️ Entry never filled")
                ss["trade"] = None
            return
        set_entry(st, t, ins)
    if not pos:
        cancel_exits(api, st)
        return finish(api, st, ss, now)
    if pos < 0:
        once(ss, "flip", now, f"{st.label}: the account is short but the bot's trade is long. Not touching it. Check Deribit.")
        return
    price = api.mark(st.instrument)
    if now >= datetime.fromisoformat(t["exit_at"]):
        return close_now(api, st, ss, "time exit", now)
    if price >= t["target"]:
        return close_now(api, st, ss, "target (bot backup)", now)
    if price <= t["stop"]:
        return close_now(api, st, ss, "stop (bot backup)", now)
    protect(api, st, ss, now)


def open_trade(api, st, ss, ev, now):
    price = api.mark(st.instrument)
    amount = api.round_amount(st.instrument, TRADE_USD, price)
    ss["trade"] = new_trade(ev, now)           # remember the trade BEFORE ordering, so a crash can't leave it unmanaged
    checkpoint()
    try:
        api.market(st.instrument, "buy", amount, label(st, ev["start"], "in"))
    except ApiError as e:
        if e.refused:
            ss["trade"] = None                   # Deribit said no: nothing is open
        raise
    t = ss["trade"]
    ins = entry_fills(st, trade_fills(api, st, t), t)
    if not ins:
        notify(f"{st.label}: BUY order sent, no fill record yet. I will check next run.", "warn", "⏳ Waiting for fill record")
        return
    set_entry(st, t, ins)
    checkpoint()
    size = notional(st, t["amount"], t["entry"])
    slip = (t["entry"] / ev["close"] - 1) * 100
    risk, reward = S.SL_U * t["u"] / t["entry"], S.TP_U * t["u"] / t["entry"]
    notify(f"{st.instrument} · the last 4 hours fell {ev['drop_pct']:.1f}%, a **{abs(ev['z']):.1f}x** normal-size drop. Buying the bounce.",
           "open_long", f"🟢 LONG opened · {st.label}",
           [("Entry", px(t["entry"]), True), ("Size", f"${size:,.0f}", True), ("Delay", f"{t['delay_min']:g} min · {slip:+.2f}% vs signal", True),
            ("Stop", f"{px(t['stop'])} (-{risk:.1%})\nrisk ≈ ${size * risk:,.2f}", True),
            ("Target", f"{px(t['target'])} (+{reward:.1%})\nreward ≈ ${size * reward:,.2f}", True),
            ("Time exit", ny_time(datetime.fromisoformat(t["exit_at"])), True),
            ("Coin total", f"{money(ss['total_pnl'])} over {ss['closed']} trades", False)])
    protect(api, st, ss, now)


def fetch(api, st, now, days):
    bars = api.ohlc(st.instrument, now - timedelta(days=days), now)
    return [b for b in bars if b[0] + timedelta(seconds=S.BAR) <= now]       # finished candles only


def maybe_enter(api, st, ss, now):
    latest = S.last_finished(now)
    after = (datetime.fromisoformat(ss["last_checked"]) if ss["last_checked"]
             else now - timedelta(minutes=MAX_DELAY_MIN + 15))      # first run: only look at fresh candles
    bars = fetch(api, st, now, 12)
    if not bars or bars[-1][0] < latest - timedelta(seconds=S.BAR):
        once(ss, "stale", now, f"{st.label}: candle data is not up to date (last candle "
                               f"{bars[-1][0]:%H:%M} UTC). Will retry next run." if bars else f"{st.label}: no candle data.")
        return
    if not api.data_source.startswith("real market"):
        once(ss, "source", now, f"{st.label}: real-market candles are unreachable (got {api.data_source}). Not trading on those. Reasons: " + " | ".join(getattr(api, "source_notes", [])))
        return
    usable, late = S.events(bars, now, after, MAX_DELAY_MIN, Z_MIN)
    if usable is None:
        once(ss, "short", now, f"{st.label}: not enough candle history yet ({len(bars)}). Will retry.")
        return
    ss["last_checked"] = bars[-1][0].isoformat()
    for ev in late:
        notify(f"{st.instrument} · a {abs(ev['z']):.1f}x drop was detected on the {ev['start']:%H:%M} UTC candle, but it is "
               f"older than {MAX_DELAY_MIN} min (the schedule ran late). No trade.", "warn", f"⏰ Missed signal · {st.label}")
    if not usable:
        return
    ev = usable[0]                                # the earliest signal that is still fresh
    why = None
    if not ENABLED:
        why = "TRADING_ENABLED is off"
    elif ss["total_pnl"] <= -MAX_LOSS_USD:
        why = f"loss limit reached ({money(ss['total_pnl'])})"
    elif api.position(st.instrument):
        why = "the account has a position that is not the bot's"
    if why:
        notify(f"{st.instrument} · {abs(ev['z']):.1f}x drop signal skipped: {why}.", "warn", f"⏭️ Skipped · {st.label}")
        return
    open_trade(api, st, ss, ev, now)


def recover(api, st, ss, now):
    """Rebuild the open trade from Deribit if state.json was lost."""
    fills = api.fills(st.instrument, now - timedelta(days=2))
    ins = [f for f in fills if f["label"].startswith(st.prefix + "-") and f["label"].endswith("-in")]
    if not ins:
        return False
    last = ins[-1]["label"]
    try:
        start = datetime.strptime(last[len(st.prefix) + 1:-3], "%Y%m%dT%H%M").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    if api.position(st.instrument) <= 0:
        return False
    bars = fetch(api, st, now, 12)
    z, atr = S.features(bars)
    idx = next((i for i, b in enumerate(bars) if b[0] == start), None)
    if idx is None:
        return False
    ev = dict(start=start, z=z[idx] or 0.0, u=atr[idx] * S.SQ, close=bars[idx][4], drop_pct=0.0)
    t = new_trade(ev, now)
    t["opened"] = (start - timedelta(minutes=2)).isoformat()
    set_entry(st, t, [f for f in ins if f["label"] == last])
    ss["trade"] = t
    notify(f"{st.label}: recovered open trade from {start:%d %b %H:%M} UTC (entry {px(t['entry'])}).", "info", "♻️ Trade recovered")
    return True


def cycle(api, st, ss, now):
    if ss["trade"] is None and not api.exists(st.instrument):
        once(ss, "missing", now, f"{st.instrument} is not listed on the Deribit testnet, so {st.label} is skipped.",
             "⚠️ Instrument not available")
        return
    if ss["trade"] is None and api.position(st.instrument) and not recover(api, st, ss, now):
        once(ss, "foreign", now, f"{st.label}: the account has a position the bot did not open. I will not touch it.")
    if ss["trade"]:
        manage(api, st, ss, now)
    if ss["trade"]:                              # signals that appear while a trade is open are ignored (as in the backtest)
        ss["last_checked"] = S.last_finished(now).isoformat()
        return
    maybe_enter(api, st, ss, now)


# ------------------------------------------------------------------ shadow ledger (what the rule WOULD have done)
def shadow_update(api, state, now):
    """Replays the rule on real candles for both hold times, so the 4h and 12h ideas get compared on the same events,
    and so late or missed live entries do not hide what the rule itself does."""
    sh = state["shadow"]
    if not sh["start"]:
        sh["start"] = now.isoformat()
    start = datetime.fromisoformat(sh["start"])
    new = []
    for st in S.STRATEGIES:
        if not api.exists(st.instrument):
            continue
        bars = api.ohlc(st.instrument, start - timedelta(days=9), now)
        if not api.data_source.startswith("real market"):
            return
        bars = [b for b in bars if b[0] + timedelta(seconds=S.BAR) <= now]
        for name, hold in VARIANTS.items():
            for tr in S.scan(bars, hold, Z_MIN, first=S.VOL_BARS + 20):
                key = f"{name}-{st.key}-{tr['entry_time']:%Y%m%dT%H%M}"
                if tr["entry_time"] >= start and key not in sh["seen"]:
                    sh["seen"].append(key)
                    new.append([name, st.key, tr["entry_time"].isoformat(), tr["exit_time"].isoformat(), round(tr["entry"], 8),
                                round(tr["exit"], 8), tr["reason"], round(tr["z"], 2), round(tr["pnl"] * 100, 4)])
    if new:
        fresh = not SHADOW.exists()
        with SHADOW.open("a", newline="") as f:
            w = csv.writer(f)
            if fresh:
                w.writerow(SHADOW_COLS)
            w.writerows(new)


def shadow_lines():
    rows = list(csv.DictReader(SHADOW.open())) if SHADOW.exists() else []
    out = []
    for name in VARIANTS:
        v = [float(r["net_pct"]) for r in rows if r["variant"] == name]
        out.append(f"{name}: {len(v)} signals · avg {sum(v) / len(v):+.2f}% per trade · {sum(x > 0 for x in v) / len(v):.0%} win"
                   if v else f"{name}: no signals yet")
    return "\n".join(out)


# ------------------------------------------------------------------ status
def current_z(api, st, now):
    bars = fetch(api, st, now, 12)
    if len(bars) < S.VOL_BARS + S.WINDOW + 5:
        return None
    z, _ = S.features(bars)
    recent = [x for x in z[-96:] if x is not None]
    return z[-1], (min(recent) if recent else None), bars[-1]


def daily_status(api, chosen, state, now):
    local = now.astimezone(S.NY)
    if local.hour < 9 or state["last_daily"] == str(local.date()):
        return
    lines = []
    for st in chosen:
        try:
            r = current_z(api, st, now)
        except (ApiError, OSError):
            r = None
        ss = state["strategies"].get(st.key, new_state())
        lines.append(f"**{st.label}**: " + (f"now {r[0]:+.1f}, lowest in 24h {r[1]:+.1f}" if r and r[1] is not None else "no data")
                     + (" · TRADE OPEN" if ss["trade"] else ""))
    notify(f"Bot is alive. A buy needs a drop score of **-{Z_MIN:g} or lower**.\n" + "\n".join(lines), "none",
           "🟢 Daily status", [("Shadow ledger (what the rule would have done)", shadow_lines(), False)])
    state["last_daily"] = str(local.date())


def test_status(rows, now):
    """Pass/fail check for the whole bot (all coins together): running total vs the simulated range and the README rule.
    All limits are per $100 trade on each coin and are scaled to TRADE_USD."""
    if not rows:
        return None
    rows = sorted(rows, key=lambda r: r["closed_utc"])
    k = TRADE_USD / 100
    start = TEST_START or rows[0]["closed_utc"][:10]
    weeks = max(1, (now.date() - datetime.fromisoformat(start).date()).days // 7)
    total = peak = dd = worst = 0.0
    for r in rows:
        p = float(r["net_pnl_usd"])
        total += p
        peak = max(peak, total)
        dd = min(dd, total - peak)
        worst = min(worst, p)
    w = min(weeks, max(RANGE))
    lo, mid, hi = (v * k for v in RANGE[w])
    llo, lhi = (v * k for v in LUCK[w])
    if dd <= DD_LIMIT * k:
        verdict = f"❌ DROP: drawdown {money(dd)} is worse than {money(DD_LIMIT * k)}"
    elif worst <= ONE_TRADE_LIMIT * k:
        verdict = f"❌ DROP: one trade lost {money(worst)} (limit {money(ONE_TRADE_LIMIT * k)}). Check stops and fills."
    elif weeks >= 104:
        verdict = (f"✅ PASS (still paper money): {money(total)} is above {money(PASS_24M * k)}" if total >= PASS_24M * k
                   else f"❌ DROP: after 24 months {money(total)} is under {money(PASS_24M * k)}")
    elif weeks >= 52:
        verdict = (f"🟢 Promising: {money(total)} is above {money(PASS_12M * k)}. Keep going to 24 months." if total >= PASS_12M * k
                   else f"❌ DROP: {money(total)} after 12 months is below {money(DROP_12M * k)}" if total < DROP_12M * k
                   else f"⚪ Inconclusive after 12 months ({money(total)}). Keep going to 24 months.")
    elif total < lo:
        verdict = "⚠️ Below the simulated worst-case range. Watch closely."
    elif total > hi:
        verdict = "🟢 Above the simulated range, but luck is still possible."
    else:
        verdict = "⚪ Inside the normal range. Too early to judge."
    return (f"Running total: **{money(total)}** after {weeks} weeks ({len(rows)} trades)\n"
            f"If the backtest edge is real, expected range at {weeks} weeks: {money(lo)} to {money(hi)} (median {money(mid)})\n"
            f"If there is no edge (pure luck): {money(llo)} to {money(lhi)}\n"
            f"Worst drawdown so far: {money(dd)} (drop if worse than {money(DD_LIMIT * k)}) · worst trade {money(worst)}\n"
            f"Rule: +{PASS_12M * k:.0f} or more at 12 months = promising, below 0 = drop; +{PASS_24M * k:.0f} or more at 24 months = pass\n{verdict}")


def results_card(state, title):
    rows = list(csv.DictReader(TRADES.open())) if TRADES.exists() else []
    fields, total, wins, count = [], 0.0, 0, 0
    for st in S.STRATEGIES:
        ss = state["strategies"].get(st.key, new_state())
        mine = [float(r["net_pnl_usd"]) for r in rows if r.get("strategy") == st.key]
        total += ss["total_pnl"]
        wins += ss["wins"]
        count += ss["closed"]
        fields.append((st.label, f"{len(mine)} trades · {sum(v > 0 for v in mine)} wins\n{money(sum(mine))}"
                                 + (" · open" if ss["trade"] else ""), True))
    fields += [("Total P&L", money(total), True), ("Win rate", f"{wins / count:.0%}" if count else "-", True),
               ("Trades", str(count), True), ("Shadow ledger (the rule itself, no delays or testnet quirks)", shadow_lines(), False)]
    status = test_status(rows, datetime.now(timezone.utc))
    if status:
        fields.append(("Pass/fail test", status, False))
    notify("Funding fees are not included.", "info", title, fields)


# ------------------------------------------------------------------ commands
def test_trade(api, st):
    """Proves orders work. Smallest size, closed straight away."""
    if not api.exists(st.instrument):
        notify(f"{st.instrument} is not listed on the testnet.", "warn", f"⚠️ Test skipped · {st.label}")
        return False
    if api.position(st.instrument):
        raise SystemExit(f"{st.instrument}: there is an open position. Close it first.")
    size = api.round_amount(st.instrument, 0, api.mark(st.instrument) if st.linear else None)
    t = f"check-{st.key}-{int(time.time())}"
    started = datetime.now(timezone.utc) - timedelta(minutes=2)
    waiting, err = 0, ""
    try:
        api.market(st.instrument, "buy", size, t + "-in")
        if api.position(st.instrument) <= 0:
            raise RuntimeError(f"expected a long position. Last order: {getattr(api, 'last_order', None)}")
        mark = api.mark(st.instrument)
        api.exit_order(st.instrument, "stop", "sell", size, mark * 0.97, t + "-stop")
        api.exit_order(st.instrument, "take", "sell", size, mark * 1.03, t + "-take")
        waiting = sum(o["label"].startswith(t) for o in api.open_orders(st.instrument))
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    finally:
        for o in api.open_orders(st.instrument):
            if o["label"].startswith(t):
                api.cancel(o["id"])
        if api.position(st.instrument) > 0:
            api.market(st.instrument, "sell", size, t + "-out", reduce_only=True)
    fills = [f for f in api.fills(st.instrument, started) if f["label"].startswith(t)]
    left = api.position(st.instrument)
    ok = waiting == 2 and not left and not err
    notify(err, "ok" if ok else "error", f"{'✅' if ok else '❗'} Test long · {st.label}: {'OK' if ok else 'PROBLEM'}",
           [("Instrument", st.instrument, True), ("Order size", f"{size:g}", True), ("Stop + target seen", f"{waiting}/2", True),
            ("Fill records", str(len(fills)), True), ("Position after", f"{left:g}", True)])
    return ok


def run_commands(cmd, chosen, now):
    state = load_state()
    ROOT["state"] = state
    if cmd == "report":
        return results_card(state, "📊 Report")
    api = Deribit()
    errors = []
    try:
        if cmd == "test":
            lines = []
            for st in chosen:
                if not api.exists(st.instrument):
                    lines.append(f"⚠️ {st.label}: {st.instrument} not listed on the testnet")
                    continue
                bars = fetch(api, st, now, 12)
                holes = sum((bars[i][0] - bars[i - 1][0]).total_seconds() != S.BAR for i in range(1, len(bars)))
                lines.append(f"✅ {st.label}: {len(bars)} candles from {api.data_source}, last {bars[-1][0]:%m-%d %H:%M} UTC, "
                             f"{holes} holes in the last 12 days" + ("" if holes < 20 else " ⚠️ many holes: signals may be skipped")
                             if bars else f"⚠️ {st.label}: no candles")
                if getattr(api, "source_notes", []):
                    lines.append("   candle sources that failed: " + " | ".join(getattr(api, "source_notes", [])))
                if not api.data_source.startswith("real market"):
                    lines.append(f"   ⚠️ {st.label}: only TESTNET candles reachable, so the bot will NOT trade this coin")
            funds = []
            for cur in ("BTC", "USDC"):
                try:
                    funds.append(f"{cur}: {api.summary(cur)['equity']}")
                except ApiError:
                    funds.append(f"{cur}: no account")
            if not notify("\n".join(lines), "ok", "✅ Connection test",
                          [("Test funds (fake)", " | ".join(funds), False), ("Note", "No orders were sent. ETH and SOL need test USDC.", False)]):
                raise SystemExit("Discord message was not delivered")
            return
        if cmd == "diag":
            fields = []
            for st in chosen:
                if not api.exists(st.instrument):
                    fields.append((st.label, f"{st.instrument}: not listed on the testnet", False))
                    continue
                info, bk = api.instrument(st.instrument), api.book(st.instrument)
                fields.append((f"{st.label} · {st.instrument}",
                               f"type {info.get('instrument_type')} · active {info.get('is_active')} · min {info.get('min_trade_amount')} "
                               f"· tick {info.get('tick_size')}\nbids {bk.get('bids', [])[:3]}\nasks {bk.get('asks', [])[:3]}\n"
                               f"mark {bk.get('mark_price')} · index {bk.get('index_price')}", False))
            notify("Instrument details and order book depth. No orders sent.", "info", "🔧 Diagnostics", fields)
            return
        if cmd == "signal":
            fields = []
            for st in chosen:
                r = current_z(api, st, now)
                fields.append((st.label, "not enough data" if not r else
                               f"drop score now **{r[0]:+.2f}** (lowest in 24h {r[1]:+.2f}) · needs ≤ -{Z_MIN:g} · "
                               f"{'**SIGNAL**' if r[0] <= -Z_MIN else 'no signal'}\nlast candle {r[2][0]:%d %b %H:%M} UTC, close {px(r[2][4])}", False))
            notify("Drop score = the last 4 hours' move divided by normal volatility. No orders sent.", "info", "🔎 Signals", fields)
            return
        if cmd == "testtrade":
            if not all([test_trade(api, st) for st in chosen]):
                errors.append("test trade")
            return
        for st in chosen:
            ss = sstate(state, st)
            try:
                if cmd == "close":
                    if ss["trade"]:
                        if ss["trade"]["entry"] is None:
                            manage(api, st, ss, now)
                        if ss["trade"]:
                            close_now(api, st, ss, "manual close", now)
                    else:
                        notify(f"{st.label}: no open bot trade to close.", "info", "Nothing to close")
                else:
                    cycle(api, st, ss, now)
            except Exception as e:                # one coin failing must not stop the others
                errors.append(st.key)
                notify(f"{st.label}: {type(e).__name__}: {e}", "error", f"❗ Error in '{cmd}' · {st.key}")
            finally:
                checkpoint()
        if cmd == "run":
            if not state["last_shadow"] or now - datetime.fromisoformat(state["last_shadow"]) >= timedelta(minutes=55):
                try:
                    shadow_update(api, state, now)
                    state["last_shadow"] = now.isoformat()
                except Exception as e:            # the ledger is a bonus: never let it break trading
                    print(f"shadow ledger failed: {type(e).__name__}: {e}")
            try:
                daily_status(api, chosen, state, now)
            except Exception as e:
                print(f"daily status failed: {type(e).__name__}: {e}")
            local = now.astimezone(S.NY)
            if local.weekday() == 6 and local.hour >= 20 and state["last_weekly"] != str(local.date()):
                results_card(state, "📊 Weekly report")
                state["last_weekly"] = str(local.date())
    finally:
        if cmd in ("run", "close"):
            save_state(state)
    if errors:
        raise SystemExit(1)


def pick(words):
    keys = {w.strip().lower() for x in words for w in x.split(",") if w.strip()}
    if not keys or "all" in keys:
        keys = {st.key for st in S.STRATEGIES}
    unknown = keys - {st.key for st in S.STRATEGIES}
    if unknown:
        raise SystemExit(f"Unknown coin: {', '.join(sorted(unknown))}. Choose from: " + ", ".join(st.key for st in S.STRATEGIES))
    allowed = {w.strip().lower() for w in ONLY.split(",")}
    return [st for st in S.STRATEGIES if st.key in keys and ("all" in allowed or st.key in allowed)]


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd not in ("run", "test", "testtrade", "signal", "diag", "report", "close"):
        raise SystemExit(f"Unknown command: {cmd}")
    chosen = pick(sys.argv[2:])
    try:
        run_commands(cmd, chosen, datetime.now(timezone.utc))
    except SystemExit:
        raise
    except Exception as e:
        notify(f"{type(e).__name__}: {e}", "error", f"❗ Error in '{cmd}'")
        raise


if __name__ == "__main__":
    main()
