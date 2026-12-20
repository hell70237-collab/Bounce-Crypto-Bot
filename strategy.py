"""The trading rule (one rule, three coins). Buy the bounce after a sharp drop.

Every finished 15-minute candle:
   z = ln(close / close 16 candles ago) / (normal 15m volatility of the past 7 days x sqrt(16))
   if z <= -Z_MIN (a drop of the last 4 hours that is at least Z_MIN times normal size)  ->  BUY at the next candle.
Exit: stop = 3 U below the entry, target = 2 U above, or after HOLD candles. U = 15m ATR(14) x 4 (a typical 4-hour move).
One trade at a time per coin. Same maths as the backtest (overreaction_search.py), written in plain Python.
Signals use real-market candles; orders go to the Deribit testnet.
"""
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
BAR = 900                    # seconds in a candle
WINDOW = 16                  # candles in the drop window (4 hours)
VOL_BARS = 672               # candles for "normal" volatility (7 days)
ATR_N = 14
SL_U, TP_U = 3.0, 2.0
COST_SIDE = 0.00075          # used only for the shadow ledger (0.075% per side, same as the backtest)
SQ = math.sqrt(WINDOW)


@dataclass(frozen=True)
class Strategy:
    key: str          # name in state.json (never change after trading)
    label: str
    instrument: str
    prefix: str       # start of every order label (never change after trading)

    @property
    def linear(self):
        return "_USDC" in self.instrument or "_USDT" in self.instrument


STRATEGIES = [
    Strategy("btc", "Bounce · BTC", "BTC-PERPETUAL", "dropbtc"),
    Strategy("eth", "Bounce · ETH", "ETH_USDC-PERPETUAL", "dropeth"),
    Strategy("sol", "Bounce · SOL", "SOL_USDC-PERPETUAL", "dropsol"),
]


# bars: list of (start datetime UTC, open, high, low, close), oldest first, FINISHED candles only
def features(bars):
    """z-score of the last-4h move and ATR for every candle (None where there is not enough history)."""
    n = len(bars)
    c = [b[4] for b in bars]
    r = [0.0] + [math.log(c[i] / c[i - 1]) for i in range(1, n)]
    z, atr = [None] * n, [0.0] * n
    a, s, s2 = None, 0.0, 0.0
    for i in range(n):
        h, l = bars[i][2], bars[i][3]
        tr = h - l if i == 0 else max(h - l, abs(h - c[i - 1]), abs(l - c[i - 1]))
        a = tr if a is None else a * (1 - 1 / ATR_N) + tr / ATR_N
        atr[i] = a
        if i - 1 >= 1:                                  # window = returns r[i-672 .. i-1]
            s += r[i - 1]
            s2 += r[i - 1] ** 2
        if i - VOL_BARS - 1 >= 1:
            s -= r[i - VOL_BARS - 1]
            s2 -= r[i - VOL_BARS - 1] ** 2
        if i >= VOL_BARS + 1 and i >= WINDOW:
            var = (s2 - s * s / VOL_BARS) / (VOL_BARS - 1)
            sd = math.sqrt(var) if var > 0 else 0.0
            if sd > 0:
                z[i] = math.log(c[i] / c[i - WINDOW]) / (sd * SQ)
    return z, atr


def secs(bars, i):
    return bars[i][0].timestamp()


def scan(bars, hold, zmin, first=700):
    """Replay the rule over history (one position at a time). Returns finished trades, costs included."""
    z, atr = features(bars)
    n, out, i = len(bars), [], first
    while i < n - hold - 3:
        zz = z[i]
        if zz is None or zz > -zmin:
            i += 1
            continue
        e, x = i + 1, i + 1 + hold
        if secs(bars, e) - secs(bars, i) != BAR or secs(bars, x) - secs(bars, e) != hold * BAR:
            i += 1
            continue
        entry, u = bars[e][1], atr[i] * SQ
        stop, tgt = entry - SL_U * u, entry + TP_U * u
        px, xi, why = bars[x][1], x, "time exit"
        for j in range(e, x):
            o, h, l = bars[j][1], bars[j][2], bars[j][3]
            if j > e and o <= stop:
                px, xi, why = o, j, "stop"; break
            if l <= stop:
                px, xi, why = stop, j, "stop"; break
            if h >= tgt:
                px, xi, why = tgt, j, "target"; break
        out.append(dict(sig=i, entry_i=e, exit_i=xi, entry_time=bars[e][0], exit_time=bars[xi][0], entry=entry, exit=px,
                        reason=why, z=zz, pnl=(px / entry - 1.0) - 2 * COST_SIDE))
        i = xi + 1
    return out


def last_finished(now):
    """Start time of the most recent candle that has finished."""
    t = int(now.timestamp()) // BAR * BAR - BAR
    return datetime.fromtimestamp(t, timezone.utc)


def events(bars, now, after, delay_min, zmin):
    """Signal candles that are new (start > after), finished, and not older than delay_min. Oldest first.
    Returns (usable events, too-late events). Each event: dict(start, z, u, close, drop_pct)."""
    if len(bars) < VOL_BARS + WINDOW + 5:
        return None, None
    z, atr = features(bars)
    usable, late = [], []
    for i in range(len(bars) - 1, max(len(bars) - 40, VOL_BARS + 1), -1):
        start = bars[i][0]
        if after and start <= after:
            break
        zz = z[i]
        if zz is None or zz > -zmin:
            continue
        if secs(bars, i) - secs(bars, i - WINDOW) != WINDOW * BAR:
            continue                                      # a hole in the data inside the 4h window: do not trust
        ev = dict(start=start, z=zz, u=atr[i] * SQ, close=bars[i][4], drop_pct=(bars[i][4] / bars[i - WINDOW][4] - 1) * 100)
        age = (now - (start + timedelta(seconds=BAR))).total_seconds() / 60
        (usable if age <= delay_min else late).append(ev)
    return usable[::-1], late[::-1]


def levels(entry, u):
    return entry - SL_U * u, entry + TP_U * u
