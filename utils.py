from __future__ import annotations
import time, decimal
from dataclasses import dataclass

decimal.getcontext().prec = 50

def now_ms() -> int:
    return int(time.time() * 1000)

def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))

def bps_to_price(px: float, bps: float) -> float:
    return px * (bps / 10000.0)

def pct_of(x: float, p: float) -> float:
    return x * (p / 100.0)

def _dec(x): return decimal.Decimal(str(x))

def round_step(value: float, step: float, mode="down") -> float:
    if step <= 0: return float(value)
    v = _dec(value); s = _dec(step)
    q = v / s
    if mode == "up":
        q = q.to_integral_value(rounding=decimal.ROUND_CEILING)
    elif mode == "near":
        q = q.to_integral_value(rounding=decimal.ROUND_HALF_UP)
    else:
        q = q.to_integral_value(rounding=decimal.ROUND_FLOOR)
    return float(q * s)

@dataclass
class Filters:
    tick_size: float
    step_size: float
    min_qty: float = 0.0
    min_notional: float = 0.0

    def q_price(self, price: float) -> float:
        return round_step(price, self.tick_size, "down")

    def q_qty(self, qty: float) -> float:
        return round_step(qty, self.step_size, "down")

class ATR:
    """RMA-ATR (совместим с Pine ta.atr)"""
    def __init__(self, length: int):
        assert length >= 1
        self.len = length
        self.rma = None
        self.prev_close = None
        self.alpha = 1.0 / length

    def _tr(self, h, l, c_prev):
        if c_prev is None: return float(h - l)
        return float(max(h - l, abs(h - c_prev), abs(l - c_prev)))

    def update_bar(self, o, h, l, c, closed: bool):
        tr = self._tr(h, l, self.prev_close)
        if self.rma is None:
            self.rma = tr
        else:
            self.rma = (1 - self.alpha) * self.rma + self.alpha * tr
        if closed:
            self.prev_close = c
        return self.rma, tr

def calc_mid_from_kline(o, h, l, c, mode: str) -> float:
    if mode == "Close": return float(c)
    if mode == "HL2":   return float((h + l) / 2.0)
    if mode == "HLC3":  return float((h + l + c) / 3.0)
    return float((o + h + l + c) / 4.0)  # OHLC4