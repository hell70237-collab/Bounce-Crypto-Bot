"""Deribit TESTNET connection (bounce bot: 15-minute candles). To use another broker, write a file with the same methods.

Orders always go to test.deribit.com (fake money). There is no switch for the real exchange.
Candles for the signal are public data from the real market (no key), so signals follow real prices.

Two kinds of instrument:
  inverse  BTC-PERPETUAL          amount = USD, margin and fees in BTC
  linear   ETH_USDC-PERPETUAL ... amount = coins (1000SHIB: units of 1000 SHIB), margin and fees in USDC
"""
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

TRADE_API = "https://test.deribit.com/api/v2"          # testnet only, on purpose
REAL_DATA_API = "https://www.deribit.com/api/v2"       # public candles only, never gets your key
BINANCE_DATA = "https://data-api.binance.vision/api/v3/klines"        # Binance public market-data host (no key, no login)
COINBASE_DATA = "https://api.exchange.coinbase.com/products/{}/candles"   # Coinbase public candles (no key)
SYMBOLS = {"BTC": {"Binance": "BTCUSDT", "Coinbase": "BTC-USD"},     # same coins the bot trades on Deribit testnet
           "ETH": {"Binance": "ETHUSDT", "Coinbase": "ETH-USD"},
           "SOL": {"Binance": "SOLUSDT", "Coinbase": "SOL-USD"}}
STABLE = ("USDC", "USDT", "USD")


class ApiError(Exception):
    def __init__(self, code, text):
        super().__init__(f"HTTP {code}: {text[:300]}")
        self.code = code

    @property
    def refused(self):
        """True when the exchange clearly said no (so nothing happened)."""
        return 400 <= self.code < 500


def rpc(base, method, params, token=None, retry=True):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(f"{base}/{method}", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "bounce-paper-bot/1.0")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    tries = 3 if retry else 1                          # orders are never repeated blindly
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read())
            if "error" in data:                        # Deribit says no
                raise ApiError(400, f"{method}: {json.dumps(data['error'])}")
            return data["result"]
        except urllib.error.HTTPError as e:
            if (e.code == 429 or e.code >= 500) and attempt < tries - 1:
                time.sleep(3 * (attempt + 1))
                continue
            raise ApiError(e.code, f"{method}: {e.read().decode(errors='replace')}") from None
        except urllib.error.URLError:
            if attempt < tries - 1:
                time.sleep(3)
                continue
            raise


def ms(when):
    return int(when.timestamp() * 1000)


class Deribit:
    def __init__(self):
        cid, secret = os.environ.get("DERIBIT_CLIENT_ID", ""), os.environ.get("DERIBIT_CLIENT_SECRET", "")
        if not cid.strip() or not secret.strip():
            raise SystemExit("Missing DERIBIT_CLIENT_ID / DERIBIT_CLIENT_SECRET")
        self.token = rpc(TRADE_API, "public/auth", {"grant_type": "client_credentials",
                         "client_id": cid.strip(), "client_secret": secret.strip()})["access_token"]
        self._info = {}
        self.data_source = "real market"
        self.source_notes = []        # why a candle source failed (shown by the test command)

    def private(self, method, retry=True, **params):
        return rpc(TRADE_API, "private/" + method, params, self.token, retry)

    def public(self, method, **params):
        return rpc(TRADE_API, "public/" + method, params)

    # ---- instruments ----
    def instrument(self, inst):
        if inst not in self._info:
            self._info[inst] = self.public("get_instrument", instrument_name=inst)
        return self._info[inst]

    def exists(self, inst):
        """True if the testnet lists this instrument."""
        try:
            self.instrument(inst)
            return True
        except ApiError as e:
            if e.refused:
                return False
            raise

    def round_amount(self, inst, usd, price=None):
        """Order amount for about `usd` of notional. usd=0 gives the smallest allowed order."""
        info = self.instrument(inst)
        linear = "_USDC" in inst or "_USDT" in inst
        step = Decimal(str(info.get("min_trade_amount") or (1 if linear else 10)))
        raw = Decimal(str(usd / price)) if linear and price else Decimal(str(usd))
        n = max((raw / step).to_integral_value(ROUND_HALF_UP), Decimal(1))
        return float(n * step)

    def round_price(self, inst, price):
        step = Decimal(str(self.instrument(inst).get("tick_size") or 0.5))
        return float((Decimal(str(price)) / step).quantize(Decimal(1), ROUND_HALF_UP) * step)

    def mark(self, inst):
        return float(self.public("ticker", instrument_name=inst)["mark_price"])

    def _candles(self, base, inst, start, end):
        out = {}
        while start < end:
            stop = min(start + timedelta(days=100), end)
            r = rpc(base, "public/get_tradingview_chart_data", {"instrument_name": inst, "resolution": "60",
                    "start_timestamp": ms(start), "end_timestamp": ms(stop)})
            for t, c in zip(r.get("ticks", []), r.get("close", [])):
                out[datetime.fromtimestamp(t / 1000, timezone.utc)] = float(c)
            start = stop
        return sorted(out.items())

    def candles(self, inst, start, end):
        """1h closes. Real-market data first; testnet data only if the real site cannot be reached."""
        try:
            bars = self._candles(REAL_DATA_API, inst, start, end)
            self.data_source = "real market"
        except (ApiError, OSError, KeyError, ValueError):
            bars = self._candles(TRADE_API, inst, start, end)
            self.data_source = "TESTNET (real market data unreachable)"
        return bars


    def _ohlc(self, base, inst, start, end):
        out = {}
        while start < end:
            stop = min(start + timedelta(days=40), end)
            r = rpc(base, "public/get_tradingview_chart_data", {"instrument_name": inst, "resolution": "15",
                    "start_timestamp": ms(start), "end_timestamp": ms(stop)})
            for t, o, h, l, c in zip(r.get("ticks", []), r.get("open", []), r.get("high", []), r.get("low", []), r.get("close", [])):
                out[datetime.fromtimestamp(t / 1000, timezone.utc)] = (float(o), float(h), float(l), float(c))
            start = stop
        return [(t,) + v for t, v in sorted(out.items())]

    def _get_json(self, url, tries=3):
        """Plain public GET (no key sent). Retries on temporary errors."""
        last = None
        for i in range(tries):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "bounce-bot/1.0 (paper trading)", "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=20) as r:
                    return json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                last = f"HTTP {e.code}"
                if e.code in (403, 404, 418, 451):          # blocked or wrong address: retrying will not help
                    break
            except (urllib.error.URLError, OSError, ValueError) as e:
                last = f"{type(e).__name__}: {str(e)[:80]}"
            time.sleep(1.5 * (i + 1))
        raise ApiError(0, f"{url.split('?')[0]} -> {last}")

    @staticmethod
    def _sane(o, h, l, c):
        return min(o, h, l, c) > 0 and h >= max(o, c, l) * 0.999999 and l <= min(o, c, h) * 1.000001

    def _binance(self, symbol, start, end):
        out, cur = {}, start
        while cur < end:
            rows = self._get_json(f"{BINANCE_DATA}?symbol={symbol}&interval=15m&startTime={ms(cur)}&endTime={ms(end)}&limit=1000")
            if not isinstance(rows, list):
                raise ApiError(0, f"Binance unexpected reply: {str(rows)[:120]}")
            if not rows:
                break
            for r in rows:
                t = float(r[0])
                t = t / 1e6 if t > 1e14 else t / 1e3                    # milliseconds (or microseconds) to seconds
                o, h, l, c = float(r[1]), float(r[2]), float(r[3]), float(r[4])
                if self._sane(o, h, l, c):
                    out[datetime.fromtimestamp(t, timezone.utc)] = (o, h, l, c)
            nxt = datetime.fromtimestamp(float(rows[-1][0]) / (1e6 if float(rows[-1][0]) > 1e14 else 1e3), timezone.utc) + timedelta(minutes=15)
            if nxt <= cur:
                break
            cur = nxt
        return [(t,) + v for t, v in sorted(out.items())]

    def _coinbase(self, product, start, end):
        out, cur = {}, start
        iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
        while cur < end:
            stop = min(cur + timedelta(minutes=15 * 250), end)
            rows = self._get_json(COINBASE_DATA.format(product) + f"?granularity=900&start={iso(cur)}&end={iso(stop)}")
            if not isinstance(rows, list):
                raise ApiError(0, f"Coinbase unexpected reply: {str(rows)[:120]}")
            for r in rows:                                             # [time, low, high, open, close, volume]
                o, h, l, c = float(r[3]), float(r[2]), float(r[1]), float(r[4])
                if self._sane(o, h, l, c):
                    out[datetime.fromtimestamp(float(r[0]), timezone.utc)] = (o, h, l, c)
            cur = stop
        return [(t,) + v for t, v in sorted(out.items())]

    def ohlc(self, inst, start, end):
        """15-minute candles (time, open, high, low, close) from the REAL market, never from testnet if avoidable.
        Order: Binance public data, Coinbase public data, Deribit real site. Testnet candles are the last resort (the bot
        refuses to trade on them). Why each source failed is kept in self.source_notes."""
        coin = inst.replace("_", "-").split("-")[0]
        self.source_notes = []
        for name, fn in (("Binance", self._binance), ("Coinbase", self._coinbase)):
            sym = SYMBOLS.get(coin, {}).get(name)
            if not sym:
                continue
            try:
                bars = fn(sym, start, end)
                if bars:
                    self.data_source = f"real market ({name})"
                    return bars
                self.source_notes.append(f"{name}: no candles returned")
            except (ApiError, OSError, KeyError, ValueError, IndexError, TypeError) as e:
                self.source_notes.append(f"{name}: {str(e)[:140]}")
        try:
            bars = self._ohlc(REAL_DATA_API, inst, start, end)
            if bars:
                self.data_source = "real market (Deribit)"
                return bars
            self.source_notes.append("Deribit: no candles returned")
        except (ApiError, OSError, KeyError, ValueError) as e:
            self.source_notes.append(f"Deribit: {str(e)[:140]}")
        bars = self._ohlc(TRADE_API, inst, start, end)
        self.data_source = "TESTNET (real market data unreachable)"
        return bars

    # ---- account ----
    def summary(self, currency):
        return self.private("get_account_summary", currency=currency)

    def position(self, inst):
        """Signed size: + long, - short, 0 flat. Only the sign and zero are relied on."""
        p = self.private("get_position", instrument_name=inst)
        size = abs(float(p.get("size") or 0))
        return -size if p.get("direction") == "sell" else size

    def fills(self, inst, since):
        """Your executed trades since a time, oldest first. Fee is converted to USD."""
        found = {}
        for historical in (False, True):               # recent (24h) and older records
            r = self.private("get_user_trades_by_instrument_and_time", instrument_name=inst,
                             start_timestamp=ms(since), end_timestamp=ms(datetime.now(timezone.utc)) + 60000,
                             count=1000, sorting="asc", historical=historical)
            for t in r.get("trades", []):
                price, fee = float(t["price"]), float(t.get("fee") or 0)
                cur = t.get("fee_currency") or "USDC"
                found[t["trade_id"]] = dict(side=t["direction"], price=price, amount=float(t["amount"]),
                                            fee_usd=fee if cur in STABLE else fee * price,
                                            label=t.get("label") or "", time=t["timestamp"])
        return sorted(found.values(), key=lambda f: f["time"])

    def open_orders(self, inst):
        found = {}
        for kind in ("all", "trigger_all"):
            for o in self.private("get_open_orders_by_instrument", instrument_name=inst, type=kind):
                found[o["order_id"]] = dict(id=o["order_id"], label=o.get("label") or "", type=o["order_type"])
        return list(found.values())

    # ---- orders ----
    def market(self, inst, side, amount, label, reduce_only=False):
        r = self.private("buy" if side == "buy" else "sell", retry=False, instrument_name=inst,
                         amount=amount, type="market", label=label, reduce_only=reduce_only)
        o = r["order"]
        self.last_order = {"state": o.get("order_state"), "filled": o.get("filled_amount"),
                           "avg_price": o.get("average_price"),
                           "reason": o.get("cancel_reason") or o.get("reject_reason") or ""}
        if o["order_state"] == "open":                 # never leave a half-filled market order working
            self.cancel(o["order_id"])
        elif not float(o.get("filled_amount") or 0):   # accepted but nothing traded (e.g. empty order book)
            raise ApiError(400, f"market order not filled (state {o['order_state']}, "
                                f"reason {self.last_order['reason'] or 'none given'})")

    def raw_position(self, inst):
        return self.private("get_position", instrument_name=inst)

    def book(self, inst):
        return self.public("get_order_book", instrument_name=inst, depth=5)

    def exit_order(self, inst, kind, side, amount, price, label):
        """kind: 'stop' or 'take'. A reduce-only market order that waits on the exchange."""
        self.private("buy" if side == "buy" else "sell", retry=False, instrument_name=inst, amount=amount,
                     type="stop_market" if kind == "stop" else "take_market", trigger="mark_price",
                     trigger_price=self.round_price(inst, price), label=label, reduce_only=True)

    def cancel(self, order_id):
        try:
            self.private("cancel", retry=False, order_id=order_id)
        except ApiError as e:
            if not e.refused:                          # refused = already filled or cancelled
                raise
