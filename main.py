from __future__ import annotations
import os, json, logging, time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from backpack_client import BpxAuth, BpxRest
from ws_stream import WsStream
from mm_engine import MarketMakerEngine

def setup_logging(log_dir: str, level: str = "INFO"):
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    fh = RotatingFileHandler(os.path.join(log_dir, "app.log"), maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt); fh.setLevel(root.level); root.addHandler(fh)
    ch = logging.StreamHandler(); ch.setFormatter(fmt); ch.setLevel(root.level); root.addHandler(ch)

def load_config(path="config.json"):
    with open(path, "r", encoding="utf-8") as f:
        txt = f.read()
    if not txt.strip():
        raise SystemExit(f"{path} is empty. Copy config.example.json to {path} and fill your keys.")
    try:
        return json.loads(txt)
    except json.JSONDecodeError as e:
        raise SystemExit(f"Invalid JSON in {path}: {e}")

def main():
    cfg = load_config()
    setup_logging(cfg["logging"]["dir"], cfg["logging"]["level"])

    api = cfg["api"]; bot = cfg["bot"]
    auth = BpxAuth(api_key_b64=api["apiKeyBase64"], priv_key_b64=api["privateKeyBase64"], window_ms=api.get("windowMs",5000))
    rest = BpxRest(api["baseUrl"], auth)

    mm = MarketMakerEngine(rest, bot, cfg["logging"]["dir"])
    mm.bootstrap_markets()
    mm.bootstrap_equity_and_pos(bot["marketType"])

    ws = WsStream(api["wsUrl"], auth)

    def on_event(stream: str, data: dict):
        if stream.startswith("kline."):
            mm.on_kline(data); mm.step()
        elif stream.startswith("bookTicker."):
            mm.on_book_ticker(data)
            if bot.get("midSource","KLINE")=="BOOK":
                mm.step()
        elif stream.startswith("account.orderUpdate"):
            mm.on_order_update(data)

    ws.on_event = on_event
    streams = [
        f"kline.{bot['interval']}.{bot['symbol']}",
        f"bookTicker.{bot['symbol']}",
        f"account.orderUpdate.{bot['symbol']}"
    ]
    ws.subscribe(streams)
    ws.start()

    # автоконверсия квоты в базовый актив — MARKET(quantity)
    try:
        if float(bot.get("autoConvertQuotePct", 0)) > 0:
            mm.auto_convert_quote(float(bot["autoConvertQuotePct"]), float(bot.get("minNotional", 0)))
    except Exception as e:
        logging.getLogger("main").exception("Auto-convert stage error: %s", e)

    try:
        while True:
            time.sleep(0.2)
    except KeyboardInterrupt:
        logging.getLogger("main").info("Shutting down…")
        ws.stop()

if __name__ == "__main__":
    main()