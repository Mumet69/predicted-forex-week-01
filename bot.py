#!/usr/bin/env python3
"""Meridian FX Trend: live forex trend bot for predicted-forex-week-01.

Runs outside the make.fun sandbox, against predicted.gg paper FX markets.
Signals come from Kraken public hourly candles for the same currency pairs;
orders go only to predicted.gg `fx` instruments (MASSIVE_FX venue).

Environment:
  CT_API_KEY (or PREDICTED_API_KEY)  agent Bearer key, required
  RACE_COMMIT8 (or COMMIT8)          first 8 hex of the submitted commit;
                                     without it the bot is observe-only
  PREDICTED_API_URL / CT_API_URL     default https://api.predicted.gg
  BOT_ONCE=1                         run a single cycle, then exit
  BOT_DRY_RUN=1                      compute and log, never order
  BOT_POLL_SECONDS                   loop cadence, default 900
  BOT_STATE_FILE                     default ./bot-state.json
"""
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
API = (os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL")
       or "https://api.predicted.gg").rstrip("/")
KEY = os.environ.get("CT_API_KEY") or os.environ.get("PREDICTED_API_KEY") or ""
COMMIT8 = (os.environ.get("RACE_COMMIT8") or os.environ.get("COMMIT8") or "").strip().lower()
ONCE = os.environ.get("BOT_ONCE") == "1"
DRY = os.environ.get("BOT_DRY_RUN") == "1"
POLL = max(60, int(os.environ.get("BOT_POLL_SECONDS", "900")))
STATE_PATH = os.environ.get("BOT_STATE_FILE", "bot-state.json")
UA = "meridian-fx-trend/1.0"

# underlying pair -> (predicted.gg symbol, Kraken public OHLC pair)
UNIVERSE = {
    "EUR-USD": ("EUR-USD.MASSIVE_FX", "EURUSD"),
    "GBP-USD": ("GBP-USD.MASSIVE_FX", "GBPUSD"),
    "AUD-USD": ("AUD-USD.MASSIVE_FX", "AUDUSD"),
    "USD-CAD": ("USD-CAD.MASSIVE_FX", "USDCAD"),
    "USD-CHF": ("USD-CHF.MASSIVE_FX", "USDCHF"),
    "USD-JPY": ("USD-JPY.MASSIVE_FX", "USDJPY"),
    "EUR-JPY": ("EUR-JPY.MASSIVE_FX", "EURJPY"),
    "EUR-GBP": ("EUR-GBP.MASSIVE_FX", "EURGBP"),
}
GROSS_CAP = 2.4          # x equity, across all pairs
PAIR_CAP = 0.55          # x equity, per pair
ORDER_CAP = 0.18         # x equity per order (venue allows 0.25)
SCORE_MIN = 0.30         # deadband: weaker trends stay flat
BAND = 0.04              # rebalance only if delta exceeds 4% of equity
DAY_HALVE = -0.012       # intraday drawdown: halve targets
DAY_HALT = -0.020        # intraday drawdown: flatten, halt for the day
EQUITY_FLOOR = 88000.0   # absolute guard, far above any liquidation zone
REBALANCE_HOURS = 3.0
CLOSE_START = datetime(2026, 12, 31, 17, 0, tzinfo=NY)   # New Year closure
CLOSE_END = datetime(2027, 1, 3, 17, 0, tzinfo=NY)
FLATTEN_AT = datetime(2027, 1, 4, 16, 20, tzinfo=NY)    # ahead of 17:00 end
RACE_END = datetime(2027, 1, 4, 16, 55, tzinfo=NY)


def log(event, **fields):
    row = {"ts": datetime.now(timezone.utc).isoformat(), "event": event}
    row.update(fields)
    print(json.dumps(row, default=str), flush=True)


class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body


def _curl(method, url, payload):
    cmd = ["curl", "-sS", "-m", "30", "-w", "\n%{http_code}", "-X", method,
           "-H", "Authorization: Bearer " + KEY, "-H", "User-Agent: " + UA,
           "-H", "Content-Type: application/json", url]
    if payload is not None:
        cmd += ["-d", json.dumps(payload)]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=45).stdout
    body, _, code = out.rpartition("\n")
    return int(code or 0), body


def api(method, path, payload=None):
    """predicted.gg JSON call with retries; urllib first, curl fallback.

    The instruments endpoint has been seen to truncate responses
    (IncompleteRead), so every failure mode is retried with backoff and
    the final attempt goes through curl, which tolerates it.
    """
    url = API + path
    last = None
    for attempt in range(4):
        try:
            if attempt == 3:
                status, body = _curl(method, url, payload)
            else:
                req = urllib.request.Request(
                    url, method=method,
                    data=None if payload is None else json.dumps(payload).encode(),
                    headers={"Authorization": "Bearer " + KEY, "User-Agent": UA,
                             "Content-Type": "application/json",
                             "Accept": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        status, body = resp.status, resp.read().decode()
                except urllib.error.HTTPError as exc:
                    status, body = exc.code, exc.read().decode(errors="replace")
            if status >= 300:
                raise ApiError(status, body)
            return json.loads(body)
        except ApiError as exc:
            if exc.status < 500 and exc.status != 429:
                raise
            last = exc
        except Exception as exc:  # IncompleteRead, timeouts, resets, bad JSON
            last = exc
        time.sleep(min(20, 2 ** attempt * 2))
    raise RuntimeError(f"api {method} {path} failed after retries: {last}")


def public_json(url):
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode())
        except Exception as exc:
            last = exc
            try:
                out = subprocess.run(["curl", "-sS", "-m", "25", url],
                                     capture_output=True, text=True, timeout=40).stdout
                return json.loads(out)
            except Exception:
                pass
            time.sleep(2 + attempt * 3)
    raise RuntimeError(f"public fetch failed {url}: {last}")


def load_state():
    try:
        with open(STATE_PATH) as fh:
            return json.load(fh)
    except Exception:
        return {"counter": 0, "pairs": {}, "day": None, "day_equity": None,
                "halted_day": None, "halted": False, "last_rebalance": 0}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=1)
    os.replace(tmp, STATE_PATH)


def ny_now():
    return datetime.now(NY)


def market_open(now):
    """False during rollover pause, weekend, and the New Year closure."""
    if CLOSE_START <= now < CLOSE_END:
        return False
    mins = now.hour * 60 + now.minute
    if 16 * 60 + 55 <= mins < 17 * 60 + 15:      # daily rollover pause
        return False
    wd = now.weekday()                            # Mon=0 .. Sun=6
    if wd == 5:                                   # Saturday
        return False
    if wd == 4 and mins >= 17 * 60:               # Friday after 17:00 NY
        return False
    if wd == 6 and mins < 17 * 60:                # Sunday before 17:00 NY
        return False
    return True


def trading_day(now):
    day = now.date()
    if now.hour >= 17:
        day += timedelta(days=1)
    return day.isoformat()


def fetch_closes(kraken_pair):
    data = public_json(
        f"https://api.kraken.com/0/public/OHLC?pair={kraken_pair}&interval=60")
    if data.get("error"):
        raise RuntimeError(f"kraken {kraken_pair}: {data['error']}")
    series = next(v for k, v in data["result"].items() if k != "last")
    return [float(c[4]) for c in series if float(c[4]) > 0]


def signal(closes):
    """Vol-normalised multi-horizon momentum score plus daily vol."""
    if len(closes) < 80:
        return 0.0, 0.005
    def ret(hours):
        return math.log(closes[-1] / closes[-1 - hours])
    hourly = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - 72, len(closes))]
    mean = sum(hourly) / len(hourly)
    var = sum((r - mean) ** 2 for r in hourly) / max(1, len(hourly) - 1)
    daily_vol = max(0.0015, math.sqrt(var) * math.sqrt(24))
    score = (0.30 * ret(6) + 0.45 * ret(24) + 0.25 * ret(72)) / daily_vol
    return score, daily_vol


def fnum(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_positions(items, usd_per_base):
    """Signed USD notional per symbol, tolerant of field naming."""
    out = {}
    for pos in items or []:
        symbol = pos.get("symbol") or pos.get("instrument") or ""
        if not symbol:
            continue
        qty = None
        for field in ("qty", "quantity", "position_qty", "net_qty", "size"):
            if pos.get(field) is not None:
                qty = fnum(pos[field])
                break
        side = str(pos.get("side") or pos.get("direction") or "").lower()
        if qty is not None and side in ("short", "sell") and qty > 0:
            qty = -qty
        notional = None
        for field in ("notional_usd", "market_value", "notional", "value_usd",
                      "net_market_value"):
            if pos.get(field) is not None:
                notional = abs(fnum(pos[field]))
                break
        if notional is None and qty is not None:
            notional = abs(qty) * usd_per_base.get(symbol, 1.0)
        if qty is not None and qty < 0:
            notional = -abs(notional or 0.0)
        elif side in ("short", "sell"):
            notional = -abs(notional or 0.0)
        entry = None
        for field in ("avg_entry_price", "average_entry_price", "entry_price",
                      "avg_price", "cost_basis_price"):
            if pos.get(field) is not None:
                entry = fnum(pos[field]) or None
                break
        out[symbol] = {"notional": notional or 0.0, "qty": qty, "entry": entry,
                       "raw": pos}
    return out


class Bot:
    def __init__(self):
        self.state = load_state()
        self.instruments = {}

    def refresh_instruments(self):
        data = api("GET", "/v1/instruments?asset_class=fx")
        self.instruments = {i["symbol"]: i for i in data.get("items", [])
                            if i.get("asset_class") == "fx"}

    def next_id(self):
        # Persist the counter BEFORE sending so a crash never reuses an id.
        self.state["counter"] = int(self.state.get("counter", 0)) + 1
        save_state(self.state)
        return f"mf1.{COMMIT8}.{self.state['counter']}"

    def place(self, symbol, side, qty):
        """One tagged market order; slices down on volume caps/conflicts."""
        attempts = 0
        tif = "gtc"
        while attempts < 5 and qty > 0:
            attempts += 1
            payload = {"client_order_id": self.next_id(), "symbol": symbol,
                       "asset_class": "fx", "side": side, "type": "market",
                       "qty": format_qty(qty)}
            if tif:
                payload["time_in_force"] = tif
            try:
                resp = api("POST", "/v1/orders", payload)
                order = resp.get("order", resp)
                log("order", symbol=symbol, side=side, qty=payload["qty"],
                    client_order_id=payload["client_order_id"],
                    status=order.get("status"),
                    filled_qty=order.get("filled_qty") or order.get("filled"))
                return order
            except ApiError as exc:
                body = exc.body or ""
                log("order_error", symbol=symbol, side=side, qty=payload["qty"],
                    status=exc.status, body=body[:240])
                if exc.status in (400, 422) and "time_in_force" in body and tif:
                    tif = "gtc" if tif == "ioc" else None
                    continue
                cap = parse_cap(body)
                if exc.status in (409, 422) and cap and cap < qty:
                    qty = cap * 0.5
                    time.sleep(3)
                    continue
                if exc.status in (409, 422, 429):
                    qty *= 0.5
                    time.sleep(5)
                    continue
                return None
        return None

    def trade_to(self, symbol, delta_usd, usd_per_base, equity):
        """Move a position by delta_usd (signed) in capped slices."""
        inst = self.instruments.get(symbol, {})
        min_qty = fnum(inst.get("min_qty"), 1.0)
        step = fnum(inst.get("qty_increment"), 1.0) or 1.0
        remaining = delta_usd
        guard = 0
        while abs(remaining) > 500 and guard < 8:
            guard += 1
            slice_usd = max(-ORDER_CAP * equity,
                            min(ORDER_CAP * equity, remaining))
            qty = abs(slice_usd) / max(usd_per_base, 1e-9)
            qty = math.floor(qty / step) * step
            if qty < min_qty:
                break
            side = "buy" if slice_usd > 0 else "sell"
            order = self.place(symbol, side, qty)
            if order is None:
                break
            filled = fnum(order.get("filled_qty") or order.get("filled"), qty)
            done_usd = filled * usd_per_base
            if done_usd < 0.25 * abs(slice_usd):
                # Thin book: wait, then try the rest smaller next cycle.
                log("thin_fill", symbol=symbol, filled_usd=round(done_usd))
                break
            remaining -= math.copysign(done_usd, slice_usd)
            time.sleep(2)

    def cycle(self):
        now = ny_now()
        account = api("GET", "/v1/account")
        equity = fnum(account.get("equity"))
        self.refresh_instruments()
        prices, scores, vols = {}, {}, {}
        for pair, (symbol, kraken) in UNIVERSE.items():
            try:
                closes = fetch_closes(kraken)
            except Exception as exc:
                log("price_error", pair=pair, error=str(exc)[:160])
                continue
            prices[pair] = closes[-1]
            scores[pair], vols[pair] = signal(closes)
            time.sleep(1.1)  # stay polite to the public endpoint
        # USD value of one unit of each pair's base currency.
        base_usd = {"EUR": prices.get("EUR-USD", 1.08),
                    "GBP": prices.get("GBP-USD", 1.27),
                    "AUD": prices.get("AUD-USD", 0.65), "USD": 1.0}
        usd_per_base = {}
        for pair, (symbol, _) in UNIVERSE.items():
            usd_per_base[symbol] = base_usd[pair.split("-")[0]]
        positions = parse_positions(api("GET", "/v1/positions").get("items"),
                                    usd_per_base)
        gross = sum(abs(p["notional"]) for p in positions.values())
        log("cycle", equity=equity, gross=round(gross), open=market_open(now),
            commit8=COMMIT8 or None, observe=not COMMIT8 or DRY,
            positions={s: round(p["notional"]) for s, p in positions.items()},
            scores={p: round(s, 2) for p, s in scores.items()})
        if not COMMIT8 or DRY:
            log("observe_only", reason="no commit8" if not COMMIT8 else "dry run",
                targets=self.targets(equity, scores, now))
            return
        if not re.fullmatch(r"[0-9a-f]{8}", COMMIT8):
            log("bad_commit8", commit8=COMMIT8)
            return
        if now >= RACE_END or not market_open(now):
            log("market_closed", ny=now.isoformat())
            return
        # Daily drawdown anchor, reset each 17:00 NY trading day.
        day = trading_day(now)
        if self.state.get("day") != day:
            self.state.update(day=day, day_equity=equity)
            save_state(self.state)
        day_dd = equity / fnum(self.state.get("day_equity"), equity) - 1 if equity else 0
        flatten = now >= FLATTEN_AT or equity < EQUITY_FLOOR \
            or day_dd <= DAY_HALT or self.state.get("halted")
        if equity < EQUITY_FLOOR:
            self.state["halted"] = True
        if day_dd <= DAY_HALT:
            self.state["halted_day"] = day
        if self.state.get("halted_day") == day and now < FLATTEN_AT:
            flatten = True
        save_state(self.state)
        if flatten:
            log("flatten", equity=equity, day_dd=round(day_dd, 4))
            for symbol, pos in positions.items():
                if abs(pos["notional"]) > 500:
                    self.trade_to(symbol, -pos["notional"],
                                  usd_per_base.get(symbol, 1.0), equity)
            return
        stopped = self.check_stops(positions, prices, vols, usd_per_base, equity)
        due = time.time() - fnum(self.state.get("last_rebalance")) \
            >= REBALANCE_HOURS * 3600
        if not due and not stopped:
            log("hold", next_rebalance_in_s=int(
                REBALANCE_HOURS * 3600 - (time.time() - fnum(self.state.get("last_rebalance")))))
            return
        targets = self.targets(equity, scores, now)
        if day_dd <= DAY_HALVE:
            targets = {s: t * 0.5 for s, t in targets.items()}
            log("day_halve", day_dd=round(day_dd, 4))
        cooldown = self.state.get("cooldown", {})
        for pair, (symbol, _) in UNIVERSE.items():
            inst = self.instruments.get(symbol)
            if inst is None:
                continue
            current = positions.get(symbol, {}).get("notional", 0.0)
            target = targets.get(symbol, 0.0)
            if cooldown.get(symbol, 0) > time.time() and abs(target) > abs(current):
                target = current
            if not inst.get("tradable", True) or inst.get("close_only"):
                target = 0.0 if abs(current) > 0 else current  # reduce only
                if abs(target) > abs(current):
                    target = current
            delta = target - current
            closing = abs(target) < 0.25 * abs(current)
            if abs(delta) < BAND * equity and not closing:
                continue
            log("rebalance", symbol=symbol, current=round(current),
                target=round(target), delta=round(delta))
            self.trade_to(symbol, delta, usd_per_base[symbol], equity)
            self.note_entry(symbol, target, prices.get(pair))
        self.state["last_rebalance"] = time.time()
        save_state(self.state)

    def targets(self, equity, scores, now):
        raw = {}
        for pair, (symbol, _) in UNIVERSE.items():
            score = scores.get(pair, 0.0)
            if abs(score) < SCORE_MIN:
                raw[symbol] = 0.0
            else:
                raw[symbol] = equity * PAIR_CAP * math.tanh(1.4 * score)
        # Cap the single-factor USD bet: most pairs share the dollar leg,
        # so correlated trends must not stack into one outsized exposure.
        def usd_leg(pair, value):
            base, quote = pair.split("-")
            if base == "USD":
                return value
            if quote == "USD":
                return -value
            return 0.0
        net_usd = sum(usd_leg(pair, raw[symbol])
                      for pair, (symbol, _) in UNIVERSE.items())
        if abs(net_usd) > 1.25 * equity:
            factor = 1.25 * equity / abs(net_usd)
            for pair, (symbol, _) in UNIVERSE.items():
                if usd_leg(pair, 1.0):
                    raw[symbol] *= factor
        gross = sum(abs(v) for v in raw.values())
        cap = GROSS_CAP * equity
        # Trim into the New Year closure: gap risk while the market is shut.
        if now.date().isoformat() == "2026-12-31" and now.hour >= 12:
            cap *= 0.55
        if gross > cap and gross > 0:
            raw = {s: v * cap / gross for s, v in raw.items()}
        return {s: round(v) for s, v in raw.items()}

    def note_entry(self, symbol, target, price):
        pairs = self.state.setdefault("pairs", {})
        if abs(target) < 500 or not price:
            pairs.pop(symbol, None)
        else:
            old = pairs.get(symbol, {})
            if (old.get("sign", 0) > 0) != (target > 0) or not old:
                pairs[symbol] = {"sign": 1 if target > 0 else -1,
                                 "ref": price, "peak": price}
        save_state(self.state)

    def check_stops(self, positions, prices, vols, usd_per_base, equity):
        """Per-pair hard stop and trailing giveback; True if any fired."""
        fired = False
        pairs = self.state.setdefault("pairs", {})
        for pair, (symbol, _) in UNIVERSE.items():
            pos = positions.get(symbol)
            price = prices.get(pair)
            if not pos or abs(pos["notional"]) < 500 or not price:
                continue
            info = pairs.get(symbol)
            if not info:  # adopted position after a restart
                ref = pos.get("entry") or price
                info = {"sign": 1 if pos["notional"] > 0 else -1,
                        "ref": ref, "peak": price}
                pairs[symbol] = info
            sign = info["sign"]
            move = sign * math.log(price / info["ref"])
            peak_move = sign * math.log(info["peak"] / info["ref"])
            if sign * (price - info["peak"]) > 0:
                info["peak"] = price
                peak_move = move
            hard = max(0.009, 1.7 * vols.get(pair, 0.005))
            trailing = peak_move > 0.006 and (peak_move - move) > max(0.0035, 0.45 * peak_move)
            if move < -hard or trailing:
                log("stop", symbol=symbol, move=round(move, 4),
                    peak=round(peak_move, 4), trailing=bool(trailing))
                self.trade_to(symbol, -pos["notional"],
                              usd_per_base[symbol], equity)
                pairs.pop(symbol, None)
                self.state.setdefault("cooldown", {})[symbol] = time.time() + 6 * 3600
                fired = True
        save_state(self.state)
        return fired


def parse_cap(body):
    for field in ("max_qty", "max_quantity", "volume_cap_qty", "cap_qty",
                  "available_qty", "max_size"):
        match = re.search(rf'"{field}"\s*:\s*"?([0-9.]+)', body or "")
        if match:
            return float(match.group(1))
    return None


def format_qty(qty):
    text = f"{qty:.8f}".rstrip("0").rstrip(".")
    return text or "0"


def main():
    if not KEY:
        log("fatal", error="CT_API_KEY / PREDICTED_API_KEY not set")
        return 2
    bot = Bot()
    log("start", api=API, once=ONCE, dry=DRY, commit8=COMMIT8 or None,
        pairs=[s for s, _ in UNIVERSE.values()])
    while True:
        try:
            bot.cycle()
        except Exception as exc:
            log("cycle_error", error=str(exc)[:300])
        if ONCE:
            return 0
        time.sleep(POLL)


if __name__ == "__main__":
    sys.exit(main())
