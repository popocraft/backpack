from __future__ import annotations
import json, threading, time, logging
from typing import Callable, List, Optional
from websocket import WebSocketApp
import certifi

from backpack_client import BpxAuth

log = logging.getLogger("bpx.ws")

class WsStream:
    def __init__(self, ws_url: str, auth: BpxAuth):
        self.url = ws_url
        self.auth = auth
        self.ws: Optional[WebSocketApp] = None
        self.thread: Optional[threading.Thread] = None
        self.on_event: Optional[Callable[[str, dict], None]] = None
        self._subs: List[str] = []
        self._stop = threading.Event()

    def _on_open(self, ws):
        log.info("WS connected")
        if self._subs:
            self._send_subscribe(self._subs)

    def _on_message(self, ws, message):
        try:
            j = json.loads(message)
        except Exception:
            log.debug("WS raw: %s", message)
            return
        stream = j.get("stream")
        data = j.get("data")
        if stream and data is not None and self.on_event:
            self.on_event(stream, data)

    def _on_error(self, ws, error):
        log.error("WS error: %s", error)

    def _on_close(self, ws, code, msg):
        log.warning("WS closed code=%s msg=%s", code, msg)

    def _send(self, obj):
        if self.ws:
            payload = json.dumps(obj, separators=(",",":"))
            log.debug("WS SEND %s", payload)
            self.ws.send(payload)

    def _send_subscribe(self, streams: List[str]):
        cmd = {"method": "SUBSCRIBE", "params": streams}
        if any(s.startswith("account.") for s in streams):
            cmd["signature"] = self.auth.ws_signature_tuple()
        self._send(cmd)

    def subscribe(self, streams: List[str]):
        self._subs = sorted(set(self._subs + streams))
        if self.ws:
            self._send_subscribe(streams)

    def start(self):
        def _loop():
            backoff = 1.0
            while not self._stop.is_set():
                try:
                    self.ws = WebSocketApp(self.url,
                                           on_open=self._on_open,
                                           on_message=self._on_message,
                                           on_error=self._on_error,
                                           on_close=self._on_close)
                    self.ws.run_forever(ping_interval=50, ping_timeout=20,
                                        sslopt={"ca_certs": certifi.where()})
                except Exception as e:
                    log.exception("WS loop exception: %s", e)
                if self._stop.is_set(): break
                time.sleep(backoff); backoff = min(30.0, backoff * 1.5)
        self.thread = threading.Thread(target=_loop, daemon=True)
        self.thread.start()

    def stop(self):
        self._stop.set()
        if self.ws:
            try: self.ws.close()
            except: pass
        if self.thread:
            self.thread.join(timeout=3)