from __future__ import annotations
import base64, logging
from typing import Dict, Any, Optional, List
from urllib.parse import urlencode
from decimal import Decimal

import requests
from nacl.signing import SigningKey

from utils import now_ms

log = logging.getLogger("bpx.client")


def _canon_value(v: Any) -> Optional[str]:
    """Канонизация значений «как в JSON» для подписи."""
    if v is None:
        return None
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        # Используем Decimal для точного представления
        d = Decimal(str(v))
        # Нормализуем: убираем trailing zeros
        normalized = d.normalize()
        # Конвертируем обратно в строку
        s = str(normalized)
        # Обрабатываем научную нотацию
        if 'E' in s or 'e' in s:
            s = format(d, 'f')
        s = s.rstrip('0').rstrip('.')
        return s or "0"
    if isinstance(v, Decimal):
        normalized = v.normalize()
        s = str(normalized)
        if 'E' in s or 'e' in s:
            s = format(v, 'f')
        s = s.rstrip('0').rstrip('.')
        return s or "0"
    return str(v)


class BpxAuth:
    """
    ED25519: msg = 'instruction=<INSTR>&<sorted_fields>&timestamp=<ms>&window=<ms>'
    X-API-KEY = base64(verifying key), X-SIGNATURE = base64(signature).
    """

    def __init__(self, api_key_b64: str, priv_key_b64: str, window_ms: int = 5000):
        self.api_key_b64 = api_key_b64.strip()
        self.window_ms = int(window_ms)
        seed = base64.b64decode(priv_key_b64.strip())
        if len(seed) != 32:
            raise ValueError("ED25519 private seed must be 32 bytes (base64-decoded)")
        self._sk = SigningKey(seed)

    def _sign_bytes(self, msg: bytes) -> str:
        sig = self._sk.sign(msg).signature
        return base64.b64encode(sig).decode()

    def sign(self, instruction: str, fields: Dict[str, Any], ts_ms: int) -> str:
        items = []
        for k, v in (fields or {}).items():
            cv = _canon_value(v)
            if cv is not None:
                items.append((k, cv))
        items.sort(key=lambda kv: kv[0])
        payload = urlencode(items, doseq=False)
        msg = f"instruction={instruction}"
        if payload:
            msg += f"&{payload}"
        msg += f"&timestamp={ts_ms}&window={self.window_ms}"
        log.debug("Signing string: %s", msg)
        return self._sign_bytes(msg.encode())

    def headers(self, instruction: Optional[str], fields: Dict[str, Any]) -> Dict[str, str]:
        ts = now_ms()
        h = {
            "Content-Type": "application/json; charset=utf-8",
            "X-API-KEY": self.api_key_b64,
            "X-TIMESTAMP": str(ts),
            "X-WINDOW": str(self.window_ms),
        }
        if instruction:
            h["X-SIGNATURE"] = self.sign(instruction, fields, ts)
        return h

    def ws_signature_tuple(self) -> list[str]:
        """Массив для приватных WS-подписок: [verifyKeyB64, signatureB64, ts, window]."""
        ts = now_ms()
        sig = self._sign_bytes(f"instruction=subscribe&timestamp={ts}&window={self.window_ms}".encode())
        return [self.api_key_b64, sig, str(ts), str(self.window_ms)]


class BpxRest:
    def __init__(self, base_url: str, auth: BpxAuth, timeout: int = 20):
        self.base = base_url.rstrip("/")
        self.auth = auth
        self.session = requests.Session()
        self.timeout = timeout

    def _req(self, method: str, path: str, *, instruction: Optional[str] = None,
             json_body: Dict[str, Any] | None = None, query: Dict[str, Any] | None = None):
        url = f"{self.base}{path}"
        fields = json_body if json_body is not None else (query or {})
        headers = self.auth.headers(instruction, fields)
        log.debug("REST %s %s body=%s query=%s", method, path, json_body, query)
        resp = self.session.request(method, url, params=query, json=json_body,
                                    headers=headers, timeout=self.timeout)
        if resp.status_code >= 400:
            log.error("REST ERROR %s %s -> %d %s", method, path, resp.status_code, resp.text)
            raise RuntimeError(f"REST {method} {path} -> {resp.status_code}: {resp.text}")
        if not resp.text:
            return None
        ct = resp.headers.get("Content-Type", "")
        return resp.json() if "application/json" in ct else resp.text

    # ---- Public ----
    def markets(self):
        return self._req("GET", "/api/v1/markets")

    def market(self, symbol: str):
        return self._req("GET", "/api/v1/market", query={"symbol": symbol})

    def depth_snapshot(self, symbol: str):
        return self._req("GET", "/api/v1/depth", query={"symbol": symbol})

    def klines(self, symbol: str, interval: str, startTime: int = None, endTime: int = None, limit: int = 200):
        params = {"symbol": symbol, "interval": interval}
        if startTime:
            params["startTime"] = startTime
        if endTime:
            params["endTime"] = endTime
        if limit:
            params["limit"] = limit
        return self._req("GET", "/api/v1/klines", query=params)

    def ticker_24h(self, symbol: str):
        """Получить 24ч статистику для символа"""
        return self._req("GET", "/api/v1/ticker/24h", query={"symbol": symbol})

    # ---- Private ----
    def capital(self):
        """
        Получить балансы аккаунта.
        Пробуем разные эндпоинты в порядке приоритета.
        """
        # Вариант 1: согласно документации
        try:
            log.debug("Trying capital endpoint: GET /api/v1/capital")
            return self._req("GET", "/api/v1/capital", instruction="balanceQuery")
        except RuntimeError as e:
            if "404" not in str(e):
                raise
            log.warning("Endpoint /api/v1/capital not found, trying alternatives...")

        # Вариант 2: возможно это wapi
        try:
            log.debug("Trying capital endpoint: GET /wapi/v1/capital")
            return self._req("GET", "/wapi/v1/capital", instruction="balanceQuery")
        except RuntimeError as e:
            if "404" not in str(e):
                raise
            log.warning("Endpoint /wapi/v1/capital not found, trying alternatives...")

        # Вариант 3: старый API
        try:
            log.debug("Trying balance endpoint: GET /api/v1/balance")
            return self._req("GET", "/api/v1/balance", instruction="balanceQuery")
        except RuntimeError as e:
            if "404" not in str(e):
                raise
            log.warning("Endpoint /api/v1/balance not found")

        # Вариант 4: account endpoint может содержать балансы
        try:
            log.debug("Trying account endpoint as fallback: GET /wapi/v1/account")
            account = self._req("GET", "/wapi/v1/account", instruction="accountQuery")
            # Если account возвращает балансы, извлечь их
            if isinstance(account, dict) and "balances" in account:
                return account["balances"]
            log.error("Account endpoint exists but doesn't contain balances")
        except RuntimeError as e:
            log.error("All capital/balance endpoints failed: %s", e)

        raise RuntimeError("Could not find working capital/balance endpoint")

    def account(self):
        """Получить информацию об аккаунте"""
        return self._req("GET", "/wapi/v1/account", instruction="accountQuery")

    def order_query(self, symbol: str, orderId: str = None, clientId: int = None):
        """Получить информацию об открытом ордере"""
        params = {"symbol": symbol}
        if orderId:
            params["orderId"] = orderId
        if clientId is not None:
            params["clientId"] = clientId
        return self._req("GET", "/api/v1/order", query=params, instruction="orderQuery")

    def place_order(self, **order):
        """
        MARKET: не слать postOnly/price/timeInForce; либо 'quantity', либо 'quoteQuantity'.
        LIMIT:  price + quantity обязательны; quoteQuantity не использовать; postOnly допустим.
        """
        if order.get("orderType") == "Market":
            order.pop("price", None)
            order.pop("postOnly", None)
            order.pop("timeInForce", None)
            if order.get("quantity") is not None and order.get("quoteQuantity") is not None:
                raise ValueError("Market order must have either quantity OR quoteQuantity, not both.")
        clean = {k: v for k, v in order.items() if v is not None}
        return self._req("POST", "/api/v1/order", json_body=clean, instruction="orderExecute")

    def place_batch_orders(self, orders: List[Dict[str, Any]]):
        """
        Размещение batch orders.
        Для подписи: каждый ордер должен иметь префикс instruction=orderExecute
        """
        clean_orders = []
        for order in orders:
            if order.get("orderType") == "Market":
                order.pop("price", None)
                order.pop("postOnly", None)
                order.pop("timeInForce", None)
                if order.get("quantity") is not None and order.get("quoteQuantity") is not None:
                    raise ValueError("Market order must have either quantity OR quoteQuantity, not both.")
            clean = {k: v for k, v in order.items() if v is not None}
            clean_orders.append(clean)

        return self._req("POST", "/api/v1/orders", json_body=clean_orders, instruction="orderExecute")

    def cancel_order(self, symbol: str, orderId: str | None = None, clientId: int | None = None):
        body = {"symbol": symbol}
        if orderId:
            body["orderId"] = orderId
        if clientId is not None:
            body["clientId"] = int(clientId)
        return self._req("DELETE", "/api/v1/order", json_body=body, instruction="orderCancel")

    def cancel_all(self, symbol: str, orderType: str = "RestingLimitOrder"):
        """
        Отменить все ордера на символе
        """
        body = {"symbol": symbol, "orderType": orderType}
        return self._req("DELETE", "/api/v1/orders", json_body=body, instruction="orderCancelAll")

    def open_orders(self, symbol: str | None = None, marketType: str | None = None):
        params = {}
        if symbol:
            params["symbol"] = symbol
        if marketType:
            params["marketType"] = marketType
        return self._req("GET", "/api/v1/orders", query=params, instruction="orderQueryAll")

    def fill_history(self, symbol: str = None, orderId: str = None, limit: int = 100, offset: int = 0):
        """Получить историю fills"""
        params = {}
        if symbol:
            params["symbol"] = symbol
        if orderId:
            params["orderId"] = orderId
        if limit:
            params["limit"] = limit
        if offset:
            params["offset"] = offset
        return self._req("GET", "/api/v1/fills", query=params, instruction="fillHistoryQueryAll")

    def order_history(self, symbol: str = None, limit: int = 100, offset: int = 0):
        """Получить историю ордеров"""
        params = {}
        if symbol:
            params["symbol"] = symbol
        if limit:
            params["limit"] = limit
        if offset:
            params["offset"] = offset
        return self._req("GET", "/api/v1/orders/history", query=params, instruction="orderHistoryQueryAll")

    def positions(self):
        """Получить открытые позиции (для фьючерсов)"""
        return self._req("GET", "/wapi/v1/positions", instruction="positionQuery")

    def collateral(self, subaccountId: int = None):
        """Получить информацию о коллатерале"""
        params = {}
        if subaccountId is not None:
            params["subaccountId"] = subaccountId
        return self._req("GET", "/wapi/v1/collateral", query=params, instruction="collateralQuery")