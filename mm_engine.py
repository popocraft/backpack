from __future__ import annotations
import logging, csv, os, random, time
from typing import Optional, Dict, Any
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_DOWN, getcontext

from utils import ATR, calc_mid_from_kline, bps_to_price, pct_of, clamp, Filters
from backpack_client import BpxRest

log = logging.getLogger("bpx.mm")
getcontext().prec = 50


def _D(x) -> Decimal: return Decimal(str(x))


def _to_float(x) -> Optional[float]:
    try:
        if x is None: return None
        return float(x)
    except (TypeError, ValueError):
        return None


def _floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0: return value
    return (value // step) * step


def _decimals_from_step(step: float | str) -> int:
    s = str(step)
    return len(s.split(".")[1].rstrip("0")) if "." in s else 0


def _format_price(price: float, tick_size: float) -> str:
    decimals = _decimals_from_step(tick_size)
    return f"{price:.{decimals}f}"


def _format_quantity(qty: float, step_size: float) -> str:
    decimals = _decimals_from_step(step_size)
    return f"{qty:.{decimals}f}"


def _parse_filters(market: Dict[str, Any]) -> Filters:
    f = market.get("filters") or {}
    price_filter = f.get("price") or {}
    qty_filter = f.get("quantity") or {}

    tick = float(price_filter.get("tickSize", 0.0001) or 0.0001)
    step = float(qty_filter.get("stepSize", 0.0001) or 0.0001)
    min_qty = float(qty_filter.get("minQuantity", 0.0) or 0.0)

    notional_filter = f.get("notional") or {}
    min_not = float(notional_filter.get("minNotional", 0.0) or 0.0)

    return Filters(tick, step, min_qty, min_not)


def sgn(x: float) -> float:
    """Sign function: returns 1.0 for positive, -1.0 for negative, 0.0 for zero"""
    return 1.0 if x > 0 else (-1.0 if x < 0 else 0.0)


@dataclass
class Bar:
    o: float = 0
    h: float = 0
    l: float = 0
    c: float = 0
    v: float = 0
    closed: bool = False


@dataclass
class SideState:
    client_id: Optional[int] = None
    order_id: Optional[str] = None
    price: Optional[float] = None
    qty: Optional[float] = None


@dataclass
class MMState:
    bid: SideState = field(default_factory=SideState)
    ask: SideState = field(default_factory=SideState)
    prev_mid: Optional[float] = None
    equity_usd: float = 0.0
    pos_qty: float = 0.0
    last_book_mid: Optional[float] = None
    last_bar: Bar = field(default_factory=Bar)
    last_equity_update: float = 0.0
    order_count_1min: int = 0
    last_order_reset: float = 0.0
    quote_count: int = 0
    # Добавляем отслеживание реальной позиции через fills
    real_position: float = 0.0


class MarketMakerEngine:
    def __init__(self, rest: BpxRest, cfg: dict, logs_dir: str):
        self.rest = rest
        self.cfg = cfg
        self.symbol = cfg["symbol"]
        self.interval = cfg["interval"]
        self.mid_source = cfg.get("midSource", "KLINE")
        self.repaint_mid = cfg.get("repaintMid", "HL2")
        self.long_bias_only = bool(cfg.get("longBiasOnly", True))
        self.post_only = bool(cfg.get("postOnly", True))
        self.stp = cfg.get("selfTradePrevention", "RejectTaker")
        self.spot_margin = bool(cfg.get("spotMargin", False))
        self.auto_borrow = bool(cfg.get("autoBorrow", False))
        self.auto_borrow_repay = bool(cfg.get("autoBorrowRepay", False))
        self.auto_lend = bool(cfg.get("autoLend", False))
        self.auto_lend_redeem = bool(cfg.get("autoLendRedeem", False))
        self.params = cfg
        self.state = MMState()
        self.filters: Filters | None = None
        self.atr = ATR(int(cfg["atrLen"]))
        # ИСПРАВЛЕНИЕ 1: Добавляем ATR(1) для slip-guard
        self.atr1 = ATR(1)
        self.trades_log_path = os.path.join(logs_dir, "trades.csv")
        self._ensure_trade_log_header()

        # Увеличенный rate limit для Backpack
        self.max_orders_per_min = 60
        # Добавляем параметр для OCO эмуляции
        self.enable_oco = cfg.get("enableOCO", False)

    def _ensure_trade_log_header(self):
        if not os.path.exists(self.trades_log_path):
            with open(self.trades_log_path, "w", newline="") as f:
                csv.writer(f).writerow(
                    ["ts", "symbol", "event", "side", "price", "qty", "quoteQty",
                     "maker", "fee", "feeAsset", "orderId", "clientId"]
                )

    def _check_rate_limit(self) -> bool:
        now = time.time()

        if now - self.state.last_order_reset >= 60:
            self.state.order_count_1min = 0
            self.state.last_order_reset = now

        if self.state.order_count_1min >= self.max_orders_per_min:
            log.warning("Rate limit reached: %d orders in last minute", self.state.order_count_1min)
            return False

        return True

    def _increment_order_count(self):
        self.state.order_count_1min += 1

    def bootstrap_markets(self):
        log.info("Loading markets and filters...")
        try:
            m = self.rest.market(self.symbol)
        except Exception:
            m = None
        if not m:
            mkts = self.rest.markets()
            m = next((mm for mm in mkts if mm.get("symbol") == self.symbol), None)
        if not m:
            raise RuntimeError(f"Symbol {self.symbol} not found")
        self.filters = _parse_filters(m)
        log.info("Filters: tickSize=%.10f stepSize=%.10f minQty=%.8f minNotional=%.8f",
                 self.filters.tick_size, self.filters.step_size, self.filters.min_qty, self.filters.min_notional)

    def bootstrap_equity_and_pos(self, market_type: str):
        try:
            caps = self.rest.capital()
        except Exception as e:
            log.error("Failed to get capital: %s", e)
            return 0.0, 0.0

        if not isinstance(caps, dict):
            log.error("Capital response is not a dict: %s", type(caps))
            return 0.0, 0.0

        base, quote = self.symbol.split("_", 1)
        base_bal = caps.get(base, {})
        quote_bal = caps.get(quote, {})

        base_av = _to_float(base_bal.get("available", "0")) or 0.0
        quote_av = _to_float(quote_bal.get("available", "0")) or 0.0

        self.state.pos_qty = base_av
        # Инициализируем реальную позицию
        self.state.real_position = base_av
        log.info("Capital: %s=%.8f  %s=%.8f", base, base_av, quote, quote_av)
        return base_av, quote_av

    def _best_ask(self) -> Optional[Decimal]:
        try:
            d = self.rest.depth_snapshot(self.symbol)
            asks = d.get("asks") or []
            if asks:
                first = asks[0]
                px = first[0] if isinstance(first, list) else first.get("p")
                pf = _to_float(px)
                if pf and pf > 0: return _D(pf)
        except Exception as e:
            log.warning("Depth fetch failed: %s", e)
        if self.state.last_book_mid and self.state.last_book_mid > 0:
            return _D(self.state.last_book_mid)
        b = self.state.last_bar
        if b and b.c and b.c > 0:
            return _D(b.c)
        return None

    def auto_convert_quote(self, quote_pct: float, min_notional_cfg: float):
        base, quote = self.symbol.split("_", 1)
        try:
            caps = self.rest.capital()
        except Exception as e:
            log.error("Auto-convert failed to get capital: %s", e)
            return

        if not isinstance(caps, dict):
            log.error("Auto-convert: capital response is not a dict")
            return

        q_bal = caps.get(quote, {})
        q_av = _D(q_bal.get("available", "0") or "0")

        if q_av <= 0:
            log.info("Auto-convert skipped: no %s available.", quote)
            return
        spend = q_av * _D(quote_pct) / _D(100)
        ask = self._best_ask()
        if not ask or ask <= 0:
            log.info("Auto-convert skipped: no price available.")
            return
        step = _D(self.filters.step_size if self.filters else "0.00000001")
        est_qty = spend / ask
        qty_dec = _floor_to_step(est_qty, step)
        if qty_dec <= 0:
            log.info("Auto-convert skipped: computed qty <= 0 (spend=%s, ask=%s)", spend, ask)
            return
        min_notional_cfg = _D(min_notional_cfg or 0)
        min_notional = max(_D(self.filters.min_notional if self.filters else 0), min_notional_cfg)
        if (ask * qty_dec) < min_notional:
            log.info("Auto-convert skipped: notional %s < minNotional %s", (ask * qty_dec), min_notional)
            return
        if self.filters and qty_dec < _D(self.filters.min_qty):
            log.info("Auto-convert skipped: qty %s < minQty %s", qty_dec, self.filters.min_qty)
            return

        qty_str = _format_quantity(float(qty_dec), self.filters.step_size if self.filters else 0.00000001)

        log.info("Auto-convert: spend≈%s %s, ask≈%s -> MARKET Bid quantity=%s %s",
                 spend.quantize(Decimal('0.000001'), rounding=ROUND_DOWN),
                 quote, ask, qty_str, base)
        try:
            res = self.rest.place_order(symbol=self.symbol, side="Bid", orderType="Market",
                                        quantity=qty_str, selfTradePrevention=self.stp)
            log.info("Auto-convert order accepted: %s", res)
        except Exception as e:
            log.exception("Auto-convert failed: %s", e)

    def on_kline(self, data: dict):
        o = _to_float(data.get("o"))
        h = _to_float(data.get("h"))
        l = _to_float(data.get("l"))
        c = _to_float(data.get("c"))
        v = _to_float(data.get("v")) or 0.0
        closed = bool(data.get("X"))
        if None in (o, h, l, c):
            log.debug("Skip kline with missing fields: %s", data)
            return
        self.state.last_bar = Bar(o, h, l, c, v, closed)
        atr_val, tr1 = self.atr.update_bar(o, h, l, c, closed)
        # ИСПРАВЛЕНИЕ 1: Обновляем ATR(1)
        atr1_val, _ = self.atr1.update_bar(o, h, l, c, closed)
        log.debug("KLINE o=%.6f h=%.6f l=%.6f c=%.6f X=%s ATR=%.8f ATR(1)=%.8f",
                  o, h, l, c, closed, atr_val, atr1_val)

    def on_book_ticker(self, data: dict):
        b = _to_float(data.get("b"))
        a = _to_float(data.get("a"))
        if a is None or b is None:
            log.debug("Skip bookTicker with missing fields: %s", data)
            return
        self.state.last_book_mid = (a + b) / 2.0
        log.debug("BOOK mid=%.8f", self.state.last_book_mid)

    def on_order_update(self, data: dict):
        e = data.get("e")
        sym = data.get("s")
        if sym != self.symbol:
            return

        cid = data.get("c")
        oid = data.get("i")

        if e == "orderAccepted":
            log.info("Order accepted: orderId=%s clientId=%s side=%s price=%s qty=%s",
                     oid, cid, data.get("S"), data.get("p"), data.get("q"))

        elif e == "orderFill":
            self._log_fill(data)

            # Обновляем реальную позицию
            side = data.get("S")
            fill_qty = _to_float(data.get("l")) or 0.0
            if side == "Bid":
                self.state.real_position += fill_qty
            elif side == "Ask":
                self.state.real_position -= fill_qty

            mid = self.compute_mid()
            if mid:
                self._force_equity_update(mid)

            # OCO эмуляция (только если включена)
            if self.enable_oco:
                if cid == self.state.bid.client_id and self.state.ask.order_id:
                    log.info("OCO trigger: Bid filled, cancelling Ask")
                    self._cancel_side("ask")
                elif cid == self.state.ask.client_id and self.state.bid.order_id:
                    log.info("OCO trigger: Ask filled, cancelling Bid")
                    self._cancel_side("bid")

        elif e == "orderModified":
            log.info("Order modified: orderId=%s clientId=%s newQty=%s", oid, cid, data.get("q"))
            if cid == self.state.bid.client_id:
                self.state.bid.qty = _to_float(data.get("q"))
            elif cid == self.state.ask.client_id:
                self.state.ask.qty = _to_float(data.get("q"))

        elif e in ("orderCancelled", "orderExpired"):
            if cid == self.state.bid.client_id:
                self.state.bid = SideState()
            if cid == self.state.ask.client_id:
                self.state.ask = SideState()
            log.info("Order %s: clientId=%s reason=%s", e, cid, data.get("R", "N/A"))

    def _log_fill(self, d: dict):
        with open(self.trades_log_path, "a", newline="") as f:
            csv.writer(f).writerow([
                d.get("E"), d.get("s"), d.get("e"), d.get("S"),
                d.get("L"), d.get("l"), d.get("Z"), d.get("m"),
                d.get("n"), d.get("N"), d.get("i") or d.get("I"), d.get("c")
            ])
        log.info("FILL side=%s price=%s qty=%s maker=%s fee=%s%s orderId=%s",
                 d.get("S"), d.get("L"), d.get("l"), d.get("m"), d.get("n"),
                 d.get("N") or "", d.get("i"))

    def compute_mid(self) -> Optional[float]:
        if self.mid_source == "BOOK" and self.state.last_book_mid:
            return self.state.last_book_mid
        b = self.state.last_bar
        if b.c > 0:
            return calc_mid_from_kline(b.o, b.h, b.l, b.c, self.repaint_mid)
        return self.state.last_book_mid

    def _force_equity_update(self, mid: float) -> float:
        try:
            caps = self.rest.capital()
        except Exception as e:
            log.error("Failed to get capital: %s", e)
            return self.state.equity_usd

        if not isinstance(caps, dict):
            log.error("Capital response is not a dict")
            return self.state.equity_usd

        base, quote = self.symbol.split("_", 1)
        base_bal = caps.get(base, {})
        quote_bal = caps.get(quote, {})

        base_av = _to_float(base_bal.get("available", "0")) or 0.0
        quote_av = _to_float(quote_bal.get("available", "0")) or 0.0

        self.state.pos_qty = base_av
        self.state.equity_usd = quote_av + base_av * mid
        self.state.last_equity_update = time.time()

        log.debug("Equity updated: base=%.8f quote=%.8f equity=$%.2f real_pos=%.8f",
                  base_av, quote_av, self.state.equity_usd, self.state.real_position)

        return self.state.equity_usd

    def compute_equity_usd(self, mid: float) -> float:
        now = time.time()

        # Обновляем баланс каждые 60 секунд
        if (now - self.state.last_equity_update) < 60:
            return self.state.equity_usd

        return self._force_equity_update(mid)

    def step(self):
        if not self.filters:
            return

        m = self.compute_mid()
        if not m:
            return

        atr_val = self.atr.rma or 0.0
        # ИСПРАВЛЕНИЕ 1: Используем ATR(1) для slip-guard
        atr1_val = self.atr1.rma or 0.0

        big_move = (self.params["slipGuardATR"] > 0.0) and (atr1_val > self.params["slipGuardATR"] * atr_val)
        b = self.state.last_bar
        liq_bad = (self.params["minVol"] > 0) and (b.v < self.params["minVol"])

        if self.state.prev_mid is None:
            mid_changed = True
        else:
            requote_threshold = self.params.get("requoteBps", 10.0)
            mid_changed = abs(m - self.state.prev_mid) > bps_to_price(m, requote_threshold)

        should_quote = (not big_move) and (not liq_bad) and mid_changed

        equity = self.compute_equity_usd(m)
        # Используем реальную позицию если она отслеживается
        pos_qty = self.state.real_position if self.state.real_position != 0 else self.state.pos_qty
        pos_usd = pos_qty * m
        max_inv_usd = pct_of(equity, self.params["invBudgetPct"])

        # Inventory Skew: -1 (all cash) to +1 (all asset)
        skew_raw = (pos_usd / max_inv_usd) if max_inv_usd > 0 else 0.0
        skew = clamp(skew_raw, -1.0, 1.0)

        # Half-spread calculation
        half_floor = bps_to_price(m, self.params["minFullBps"] * 0.5)
        half_ceil = bps_to_price(m, self.params["maxFullBps"] * 0.5)
        half_atr = self.params["kATR"] * atr_val
        half_w = clamp(half_atr, half_floor, half_ceil)

        # Bull bias (optional)
        use_bull_bias = self.params.get("useBullBias", False)
        bull_shift = bps_to_price(m, self.params.get("bullBiasBps", 25.0)) if use_bull_bias else 0.0

        # Inventory Offset с правильной формулой
        skew_damp = self.params.get("skewDamp", 0.30)
        inv_offset = skew_damp * abs(skew) * half_w * sgn(skew)

        # ИСПРАВЛЕНИЕ 2: Правильное применение inventory offset
        # When skew > 0 (много актива): offset положительный
        #   -> bid отодвигается вниз: bid = m - half_w - offset
        #   -> ask приближается: ask = m + half_w - offset
        # When skew < 0 (много кэша): offset отрицательный
        #   -> bid приближается: bid = m - half_w - offset (двойной минус = плюс)
        #   -> ask отодвигается: ask = m + half_w - offset (минус на минус = плюс)
        bid_px = m - half_w + bull_shift - inv_offset
        ask_px = m + half_w + bull_shift + inv_offset

        # Order sizing с усилением
        base_usd = pct_of(equity, self.params["baseOrderPct"])
        size_amp = self.params.get("sizeAmp", 1.5)

        # Усиление размера при дисбалансе
        ask_mult = 1.0 + size_amp * max(0.0, skew)  # Больше продаём когда много актива
        bid_mult = 1.0 + size_amp * max(0.0, -skew)  # Больше покупаем когда много кэша

        ask_usd = base_usd * ask_mult
        bid_usd = base_usd * bid_mult

        ask_qty = (ask_usd / ask_px) if ask_px > 0 else 0.0
        bid_qty = (bid_usd / bid_px) if bid_px > 0 else 0.0

        # Budget checks
        can_buy = pos_usd < max_inv_usd
        can_sell = pos_qty > 0 if self.long_bias_only else True

        # Quantize prices and quantities
        ask_px_q = self.filters.q_price(ask_px)
        bid_px_q = self.filters.q_price(bid_px)
        ask_qty_q = self.filters.q_qty(ask_qty)
        bid_qty_q = self.filters.q_qty(bid_qty)

        # Minimum notional check
        min_notional_cfg = float(self.params.get("minNotional", 0.0) or 0.0)
        min_notional = max(self.filters.min_notional, min_notional_cfg)

        ask_ok = (ask_qty_q >= self.filters.min_qty and
                  (ask_px_q * ask_qty_q) >= min_notional)
        bid_ok = (bid_qty_q >= self.filters.min_qty and
                  (bid_px_q * bid_qty_q) >= min_notional)

        log.info(
            "MM mid=%.6f halfW=%.6f invOff=%.6f skew=%.4f pos$=%.2f maxInv$=%.2f base$=%.2f "
            "bidMult=%.2f askMult=%.2f canBuy=%s canSell=%s bigMove=%s volBad=%s shouldQuote=%s "
            "ATR(1)=%.6f",
            m, half_w, inv_offset, skew, pos_usd, max_inv_usd, base_usd,
            bid_mult, ask_mult, can_buy, can_sell, big_move, liq_bad, should_quote,
            atr1_val)

        if should_quote:
            if not self._check_rate_limit():
                log.warning("Skipping quote due to rate limit")
                return

            # Отменяем старые ордера перед установкой новых
            self._cancel_both()

            self.state.quote_count += 1

            # Размещаем новые ордера
            if can_buy and bid_ok:
                self.state.bid = self._place_limit("Bid", bid_px_q, bid_qty_q)

            if can_sell and ask_ok:
                self.state.ask = self._place_limit("Ask", ask_px_q, ask_qty_q)

            self.state.prev_mid = m

    def _new_client_id(self) -> int:
        return random.randint(1, 2 ** 31 - 1)

    def _place_limit(self, side: str, price: float, qty: float) -> SideState:
        cid = self._new_client_id()

        price_str = _format_price(price, self.filters.tick_size)
        qty_str = _format_quantity(qty, self.filters.step_size)

        body = dict(
            symbol=self.symbol,
            side=side,
            orderType="Limit",
            price=price_str,
            quantity=qty_str,
            timeInForce="GTC",
            postOnly=bool(self.post_only),
            selfTradePrevention=self.stp
        )

        # Добавляем параметры маржи для спот-маркетов
        if self.params["marketType"] == "SPOT" and self.spot_margin:
            body.update({
                "autoBorrow": bool(self.auto_borrow),
                "autoBorrowRepay": bool(self.auto_borrow_repay),
                "autoLend": bool(self.auto_lend),
                "autoLendRedeem": bool(self.auto_lend_redeem),
            })

        try:
            body["clientId"] = cid
            res = self.rest.place_order(**body)
            oid = (isinstance(res, dict) and res.get("id")) or None
            log.info("PLACE %s %s price=%s qty=%s clientId=%s -> orderId=%s (quoteCount=%d)",
                     side, self.symbol, price_str, qty_str, cid, oid, self.state.quote_count)

            self._increment_order_count()

            return SideState(client_id=cid, order_id=oid, price=float(price_str), qty=float(qty_str))
        except Exception as e:
            log.error("Failed to place %s order: %s", side, e)
            return SideState()

    def _cancel_side(self, side: str):
        st = self.state.bid if side == "bid" else self.state.ask

        if st.order_id is None:
            log.debug("No orderId to cancel for %s", side)
            return

        try:
            self.rest.cancel_order(symbol=self.symbol, orderId=st.order_id)
            log.info("CANCEL %s orderId=%s", side.upper(), st.order_id)
        except Exception as e:
            log.error("Cancel %s failed: %s", side, e)
        finally:
            if side == "bid":
                self.state.bid = SideState()
            else:
                self.state.ask = SideState()

    def _cancel_both(self):
        """Отменяет оба ордера (bid и ask)"""
        for s in ("bid", "ask"):
            self._cancel_side(s)