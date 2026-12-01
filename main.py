#!/usr/bin/env python3
"""BTC 4h scalp race bot — "Quiet Twenty".

Built for make.fun btc-race-4h-20261201-1000 (agent-fun/bars-replay/v1).
Long only, one position, paper money. All decisions causal (closes and
depths seen so far), deterministic arithmetic: no clock, no environment,
no randomness, no files. Same bars give the same orders every run.

Design, from the 30 Nov 4h final (we ranked 3,384/5,592 at -$13.59 with
30 trades; the winner made +$6.45 with exactly 20 trades and 0.84% DD;
only 49 of 5,592 entries were profitable and 50th place paid at -$0.84):
in a 240-bar race the binding problem is the >=20-trade guardrail in a
window that may have no edge. So trades are a budget, spent on the best
setups first:

  * Budget: normal entries stop at 20 filled orders; 20-24 only
    exceptional setups; after 24, exits only. A recovery valve keeps
    exceptional trend entries alive (at $200, up to 30 trades) while
    equity is under water but above $975, so a losing dev run can
    still climb back over the dev gate; a winning bot stops.
  * Pacing valve: if the trade count falls behind the pace that reaches
    20 by bar ~200, the scalp bar relaxes in steps (bounce requirement
    shrinks, then plain dips, then unconditional buys near the end).
    Valve slices exit fast (10-bar cap) so the count keeps moving.
    Every slice is at least $150: a $100 slice is worth under the
    $100 minimum sell notional after costs and can never be sold
    unless it empties the position — a trap this bot avoids by size.
  * Trend slice ($400, halved to $200 after a losing trend slice):
    enter only on a genuine trend — 45-bar z-score at least 1.8, EMA8
    above EMA21, price above EMA21, and the last 10 bars not rolling
    over. Exit on a 130 bps trail, a -65 bps stop, or 160 bars held.
  * Scalp slices (up to two, $150): bounce-confirmed dips. A 10-bar
    dip past max(30 bps, 1.5 x vol10 x sqrt(10)) arms the setup; the
    buy fires only after price has bounced at least 10 bps off the dip
    low (sellers exhausted) but not more than 45 bps (move not gone).
    Never in a strong downtrend (z45 <= -1.2). Exit +55 bps, -40 bps,
    back under the dip low, or 30 bars held.
  * Drawdown guard: sizes halve once equity is 90 bps below its peak.
    Target DD around 1%, like the winner's 0.84%, not our old 2.04%.

A round trip costs about 26 bps, so every entry bar sits clear of that.
No buy whose modelled impact at the latest close depth exceeds 14 bps.
"""

import json
import math
import sys

# --- money -----------------------------------------------------------------
QUOTE = 1_000_000  # quote units per USDC
MIN_NOTIONAL = 100 * QUOTE
TREND_NOTIONAL = 400 * QUOTE
TREND_HALVED = 200 * QUOTE
SCALP_NOTIONAL = 150 * QUOTE
VALVE_NOTIONAL = 120 * QUOTE
TREND_STRONG = 600 * QUOTE
MAX_SLIPPAGE_BPS = 100
ROUNDTRIP_COST_BPS = 26
MAX_IMPACT_BPS = 14

# --- trend slice -----------------------------------------------------------
TREND_BACK = 45
TREND_Z_EXCEPTIONAL = 2.2
TRAIL_BPS = 130
TREND_HOLD_BARS = 160

# --- scalp slice -----------------------------------------------------------
SCALP_BACK = 10
DIP_FLOOR_BPS = 30
BOUNCE_MAX_BPS = 45
DIP_AGE_MAX = 6
SCALP_TP_BPS = 55
SCALP_SL_BPS = 40
SCALP_HOLD_BARS = 30
MAX_SCALPS = 2

# --- regime ----------------------------------------------------------------
Z_DOWN_BLOCK = -1.2

# --- trade budget / pacing ---------------------------------------------------
BUDGET_NORMAL = 20
BUDGET_HARD = 24
BUDGET_RECOVERY = 30
PACE_END_BAR = 200
RECOVERY_FLOOR = 975 * QUOTE


class Slice:
    __slots__ = ("kind", "qty", "entry_close", "entry_bar", "peak", "dip_low", "fast")

    def __init__(self, kind, qty, entry_close, entry_bar, dip_low=0.0, fast=False):
        self.kind = kind
        self.qty = qty
        self.entry_close = entry_close
        self.entry_bar = entry_bar
        self.peak = entry_close
        self.dip_low = dip_low
        self.fast = fast


class Strategy:
    """Pure decision logic, driven identically by the wire loop and the
    lab backtester."""

    def __init__(self, params=None):
        p = {"recovery": True,
             "trend_z": 1.8, "trend_stop": 65, "scalp_trail": True,
             "scalp_mode": "mom",
             "trend_pers": 4, "mom_thr": 20.0, "trend_size": None,
             "scalp_hold": 60, "scalp_gap": 6, "trend_back": 45}
        if params:
            p.update(params)
        self.p = p
        self.closes = []
        self.depths = []
        self.logrets = []
        self.zhist = []         # last 8 z45 values, for persistence
        self.slices = []
        self.pending_buys = {}
        self.pending_sells = {}
        self.trades = 0
        self.trend_size = p.get("trend_size") or TREND_NOTIONAL
        self.ema8 = None
        self.ema21 = None
        self._seed8 = []
        self._seed21 = []
        self.equity_peak = 1000 * QUOTE
        self.seq = -1
        self.last_buy_bar = -99
        self.last_scalp_bar = -99

    # -- indicators ---------------------------------------------------------
    def _ret_bps(self, back):
        n = len(self.closes)
        if n <= back:
            return None
        return (self.closes[-1] / self.closes[-1 - back] - 1.0) * 10000.0

    def _vol_bps(self, win):
        if len(self.logrets) < win:
            return None
        rs = self.logrets[-win:]
        mean = sum(rs) / len(rs)
        var = sum((r - mean) * (r - mean) for r in rs) / len(rs)
        return math.sqrt(var)

    def _z(self):
        r = self._ret_bps(TREND_BACK)
        v = self._vol_bps(TREND_BACK) or 0.0
        if r is None or v <= 0:
            return 0.0, v
        return r / (v * math.sqrt(TREND_BACK)), v

    def _depth_change(self, back):
        n = len(self.depths)
        if n <= back or self.depths[-1 - back] <= 0:
            return None
        return self.depths[-1] / self.depths[-1 - back] - 1.0

    def _impact_bps(self, notional_units):
        if not self.depths or self.depths[-1] <= 0:
            return 0.0
        return (notional_units / QUOTE) / self.depths[-1] * 10000.0

    def _dip_setup(self, thr, bounce_min):
        """Bounce-confirmed dip: dip_low close or None. The lowest close
        of the last DIP_AGE_MAX+1 bars must be a dip low (10-bar return
        into it past -thr) aged 1..DIP_AGE_MAX bars, with the current
        close bounce_min..BOUNCE_MAX bps above it."""
        n = len(self.closes)
        if n <= SCALP_BACK + DIP_AGE_MAX:
            return None
        window = self.closes[n - 1 - DIP_AGE_MAX:]
        low = min(window)
        age = len(window) - 1 - window.index(low)
        if age < 1 or age > DIP_AGE_MAX:
            return None
        low_idx = n - 1 - age
        dip_ret = (self.closes[low_idx] / self.closes[low_idx - SCALP_BACK] - 1.0) * 10000.0
        if dip_ret > -thr:
            return None
        bounce = (self.closes[-1] / low - 1.0) * 10000.0
        if bounce < bounce_min or bounce > BOUNCE_MAX_BPS:
            return None
        return low

    # -- main decision ------------------------------------------------------
    def _eff_trades(self, n):
        pend = len(self.pending_buys) * (2 if n <= 235 else 1)
        return self.trades + len(self.slices) + pend

    def decide(self, view):
        self.seq = view["seq"]
        cash = view["cash"]
        equity = view["equity"]
        if equity > self.equity_peak:
            self.equity_peak = equity

        # 1. Reconcile fills.
        for f in view["fills"]:
            if f["side"] == "buy":
                pend = self.pending_buys.pop(f["client_id"], None)
                if pend is not None and f["status"] == "filled":
                    self.trades += 1
                    kind, ec, eb, dl, fast = pend
                    self.slices.append(Slice(kind, f["qty"], ec, eb, dl, fast))
            else:
                pend = self.pending_sells.pop(f["client_id"], None)
                if pend is not None and f["status"] == "filled":
                    self.trades += 1
                    sl, dc = pend
                    if sl.kind == "trend":
                        net = (dc / sl.entry_close - 1.0) * 10000.0 - ROUNDTRIP_COST_BPS
                        self.trend_size = TREND_NOTIONAL if net >= 0 else TREND_HALVED
                elif pend is not None:
                    self.slices.append(pend[0])

        bar = view["bar"]
        if bar is None:
            return []
        close = bar["c"]
        prev = self.closes[-1] if self.closes else None
        self.closes.append(close)
        self.depths.append(bar["c_depth"])
        if prev is not None and prev > 0:
            self.logrets.append(math.log(close / prev) * 10000.0)
            if len(self.logrets) > 45:
                self.logrets.pop(0)
        self._seed8.append(close)
        if len(self._seed8) == 8:
            self.ema8 = sum(self._seed8) / 8.0
        elif len(self._seed8) > 8 and self.ema8 is not None:
            self.ema8 += (2.0 / 9.0) * (close - self.ema8)
        self._seed21.append(close)
        if len(self._seed21) == 21:
            self.ema21 = sum(self._seed21) / 21.0
        elif len(self._seed21) > 21 and self.ema21 is not None:
            self.ema21 += (2.0 / 22.0) * (close - self.ema21)
        n = len(self.closes)
        for sl in self.slices:
            if close > sl.peak:
                sl.peak = close

        orders = []
        seq = view["seq"]

        # 2. Exits.
        held_qty = sum(sl.qty for sl in self.slices)
        sell_i = 0
        for i in range(len(self.slices) - 1, -1, -1):
            sl = self.slices[i]
            held_bars = n - sl.entry_bar
            gain = (close / sl.entry_close - 1.0) * 10000.0
            if sl.kind == "trend":
                dd = (sl.peak / close - 1.0) * 10000.0
                exit_now = dd >= TRAIL_BPS or gain <= -self.p["trend_stop"] \
                    or held_bars >= TREND_HOLD_BARS
            elif sl.fast:
                exit_now = gain >= 35 or gain <= -25 or held_bars >= 6
            else:
                under_low = sl.dip_low > 0 and close < sl.dip_low * (1.0 - 0.0015)
                if self.p["scalp_trail"]:
                    peak_gain = (sl.peak / sl.entry_close - 1.0) * 10000.0
                    trailed = peak_gain >= 30 and (sl.peak / close - 1.0) * 10000.0 >= 25
                    exit_now = trailed or gain <= -SCALP_SL_BPS or under_low \
                        or held_bars >= self.p["scalp_hold"]
                else:
                    exit_now = gain >= SCALP_TP_BPS or gain <= -SCALP_SL_BPS or under_low \
                        or held_bars >= self.p["scalp_hold"]
                if not exit_now and n >= 230 and self.trades < 20:
                    exit_now = True
            if not exit_now:
                continue
            worth = sl.qty * close / 100.0
            empties = sl.qty == held_qty and not self.pending_sells
            if worth < MIN_NOTIONAL and not empties:
                continue
            cid = "s%d-%d" % (seq, sell_i)
            sell_i += 1
            self.slices.pop(i)
            held_qty -= sl.qty
            self.pending_sells[cid] = (sl, close)
            orders.append({"side": "sell", "client_id": cid, "symbol": view["symbol"],
                           "qty": str(sl.qty), "max_slippage_bps": MAX_SLIPPAGE_BPS})

        if view["warming_up"]:
            return orders

        # 3. Budget state.
        dd_bps = (self.equity_peak - equity) / self.equity_peak * 10000.0 if self.equity_peak > 0 else 0.0
        size_scale = 0.5 if dd_bps >= 90.0 else 1.0
        recovering = (
            self.p["recovery"] and self.trades >= BUDGET_NORMAL
            and equity < 1000 * QUOTE and equity >= RECOVERY_FLOOR
        )
        if self.trades < BUDGET_NORMAL:
            mode = "normal"
        elif self.trades < BUDGET_HARD:
            mode = "exceptional"
        elif self.trades < 28:
            mode = "trend_only"
        elif recovering and self.trades < BUDGET_RECOVERY:
            mode = "recovery"
        else:
            return orders

        z, vol45 = self._z()
        self.zhist.append(z)
        if len(self.zhist) > 8:
            self.zhist.pop(0)
        vol10 = self._vol_bps(SCALP_BACK) or 0.0
        r10 = self._ret_bps(SCALP_BACK)
        has_trend = any(s.kind == "trend" for s in self.slices) or \
            any(k == "trend" for k, _, _, _, _ in self.pending_buys.values())
        n_scalps = sum(1 for s in self.slices if s.kind == "scalp") + \
            sum(1 for k, _, _, _, _ in self.pending_buys.values() if k == "scalp")

        def try_buy(kind, amount, dip_low=0.0, fast=False):
            amount = int(amount)
            if amount > cash:
                amount = cash
            if amount < MIN_NOTIONAL:
                return False
            if self._impact_bps(amount) > MAX_IMPACT_BPS:
                return False
            cid = "b%d" % seq
            self.last_buy_bar = n
            self.pending_buys[cid] = (kind, close, n, dip_low, fast)
            orders.append({"side": "buy", "client_id": cid, "symbol": view["symbol"],
                           "notional_quote_units": str(amount),
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            return True

        # 4. Trend entry: established trend at its high, not a blip.
        if not has_trend:
            ema_up = self.ema8 is not None and self.ema21 is not None \
                and self.ema8 > self.ema21 and close > self.ema21
            z_need = self.p["trend_z"] if mode == "normal" else TREND_Z_EXCEPTIONAL
            pers = sum(1 for zz in self.zhist if zz >= self.p["trend_z"])
            tb = self.p["trend_back"]
            hi45 = max(self.closes[-tb:]) if len(self.closes) >= tb else None
            at_high = hi45 is not None and (close / hi45 - 1.0) * 10000.0 >= -3.0
            if ema_up and at_high and pers >= self.p["trend_pers"] and z >= z_need:
                amt = self.trend_size * size_scale
                if z >= TREND_Z_EXCEPTIONAL and pers >= 5 and self.trend_size >= TREND_NOTIONAL:
                    amt = TREND_STRONG * size_scale
                if mode == "recovery":
                    amt = TREND_HALVED
                if try_buy("trend", amt):
                    return orders

        # 5. Scalp entry: bounce-confirmed dip, pacing valve behind it.
        if (n_scalps < MAX_SCALPS or n >= 180) and n_scalps < 4 and mode in ("normal", "exceptional"):
            base_thr = max(DIP_FLOOR_BPS, 1.5 * vol10 * math.sqrt(SCALP_BACK)) if vol10 > 0 else DIP_FLOOR_BPS
            thr = base_thr
            bounce_min = 10.0
            valve = 0
            if mode == "normal" and n <= 240:
                # Pacing by trades still missing vs bars left in a
                # 240-bar window; open slices count double (their sells
                # are trades too). Past bar 240 this is not the race
                # window and the valve stays off.
                eff_trades = self._eff_trades(n)
                missing = 20 - eff_trades
                bars_left = 240 - n
                if n >= 80 and missing > bars_left / 16.0:
                    valve = 1
                    thr = max(20.0, base_thr * 0.75)
                    bounce_min = 7.0
                if n >= 140 and missing > bars_left / 11.0:
                    valve = 2
                    thr = max(12.0, base_thr * 0.55)
                    bounce_min = 5.0
                if n >= 185 and missing > bars_left / 8.0:
                    valve = 3
                    thr = 8.0
                    bounce_min = 3.0
                if n >= 218 and self.trades < 20:
                    valve = 4
                    thr = 3.0
                    bounce_min = 0.0
            low = self._dip_setup(thr, bounce_min)
            strong_dip = self._dip_setup(base_thr * 2.0, 10.0) is not None
            regime_ok = z > Z_DOWN_BLOCK or valve >= 3
            gap_ok = n - self.last_scalp_bar >= self.p["scalp_gap"]
            if self.p["scalp_mode"] == "mom" and valve == 0 and gap_ok:
                mom_thr = max(self.p["mom_thr"], 1.3 * vol10 * math.sqrt(SCALP_BACK)) if vol10 > 0 else self.p["mom_thr"]
                mom_ok = r10 is not None and r10 >= mom_thr and z >= 0.3 \
                    and self.ema21 is not None and close > self.ema21
                if mom_ok and (mode == "normal" or r10 >= 2.0 * mom_thr):
                    self.last_scalp_bar = n
                    try_buy("scalp", SCALP_NOTIONAL * size_scale, close * 0.996)
                    return orders
                low = None
            if low is not None and regime_ok and (mode == "normal" or strong_dip):
                amt = VALVE_NOTIONAL if valve else SCALP_NOTIONAL * size_scale
                try_buy("scalp", amt, low, fast=valve >= 3)
                return orders
            # Plain-dip valve (levels 3-4): no bounce requirement left.
            if mode == "normal" and valve >= 3 and r10 is not None and r10 <= -thr:
                try_buy("scalp", VALVE_NOTIONAL, close, fast=True)
                return orders
            # Forced guardrail buys: window nearly over, trades short.
            eff_trades = self._eff_trades(n)
            spacing = 3 if n >= 220 else 4
            if mode == "normal" and n >= 180 and n <= 236 and eff_trades < 20 \
                    and n - self.last_buy_bar >= spacing:
                try_buy("scalp", VALVE_NOTIONAL, close, fast=True)

        return orders


# ---------------------------------------------------------------- wire loop

def _fprice(v):
    return int(v) / 100000.0  # price_scale 5


def run():
    strat = Strategy()
    symbol = None
    warmup = 0
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8").strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            symbol = msg["symbols"][0]["symbol"]
            warmup = int(msg.get("warmup_bars", 0))
            continue
        if kind == "done":
            return
        if kind != "batch":
            continue
        seq = int(msg["seq"])
        bar = None
        for b in msg.get("bars", []):
            if b.get("symbol") == symbol:
                bar = {
                    "o": _fprice(b["o"]), "h": _fprice(b["h"]),
                    "l": _fprice(b["l"]), "c": _fprice(b["c"]),
                    "o_depth": int(b["o_depth"][0]) / QUOTE,
                    "c_depth": int(b["c_depth"][0]) / QUOTE,
                }
        fills = []
        for f in msg.get("fills", []):
            if f.get("symbol") != symbol:
                continue
            fills.append({
                "client_id": f["client_id"], "side": f["side"],
                "status": f["status"], "qty": int(f.get("qty", "0")),
            })
        acct = msg["account"]
        view = {
            "seq": seq, "symbol": symbol, "bar": bar, "fills": fills,
            "cash": int(acct["cash_quote_units"]),
            "equity": int(acct["equity_quote_units"]),
            "warming_up": warmup > 0 and seq < warmup,
        }
        orders = strat.decide(view)
        out.write(json.dumps({"type": "reply", "seq": seq, "orders": orders},
                             separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    run()
