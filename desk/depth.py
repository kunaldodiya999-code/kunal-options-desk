"""Order book (OPEN orders) and traded volume (EXECUTED orders) for one instrument (owner 4 Dec 2026).

OPEN ORDERS: FYERS "TBT" websocket = up to 50 price levels a side (price, quantity, number of orders) and the total buy /
sell quantity. FYERS offers it for NSE futures and options; when it is not available (e.g. BSE, or no data within
20 s) the desk falls back to the normal price websocket's 5-level depth ("DepthUpdate"). Websockets do not count
towards FYERS' 5,000 REST calls a day.
EXECUTED ORDERS: built from the live trades the desk receives: every rise of the day's volume is a trade at the last
price; it is a BUY when it trades at (or above) the ask a moment before, a SELL at (or below) the bid, otherwise the
tick rule (higher than the last trade = buy). Kept per price for today and rebuilt from the saved ticks on a restart.
Information only: nothing here places an order.
"""

from __future__ import annotations

import json
import math
import threading
import time as _time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from desk.candles import IST

LEVELS = 50
FALLBACK_AFTER = 20.0          # seconds without 50-level data before using the 5-level depth


def book_from_tbt(symbol: str, d: Any, levels: int = LEVELS) -> dict:
    """A FYERS TBT Depth object (or anything with the same fields) -> plain book dict."""
    bids = [(float(d.bidprice[i]), float(d.bidqty[i]), int(d.bidordn[i])) for i in range(levels)
            if d.bidprice[i] and d.bidqty[i]]
    asks = [(float(d.askprice[i]), float(d.askqty[i]), int(d.askordn[i])) for i in range(levels)
            if d.askprice[i] and d.askqty[i]]
    return {"symbol": symbol, "bids": sorted(bids, key=lambda x: -x[0]), "asks": sorted(asks, key=lambda x: x[0]),
            "tbq": float(getattr(d, "tbq", 0) or 0), "tsq": float(getattr(d, "tsq", 0) or 0),
            "source": f"FYERS {levels}-level", "ts": _time.time()}


def book_from_depth5(symbol: str, msg: dict) -> dict:
    """The price websocket's 'DepthUpdate' message (bid_price1..5, bid_size1..5, bid_order1..5 ...) -> book dict."""
    bids, asks = [], []
    for i in range(1, 6):
        bp, bq, bo = msg.get(f"bid_price{i}"), msg.get(f"bid_size{i}"), msg.get(f"bid_order{i}")
        ap, aq, ao = msg.get(f"ask_price{i}"), msg.get(f"ask_size{i}"), msg.get(f"ask_order{i}")
        if bp and bq:
            bids.append((float(bp), float(bq), int(bo or 0)))
        if ap and aq:
            asks.append((float(ap), float(aq), int(ao or 0)))
    return {"symbol": symbol, "bids": sorted(bids, key=lambda x: -x[0]), "asks": sorted(asks, key=lambda x: x[0]),
            "tbq": float(msg.get("tot_buy_qty") or 0), "tsq": float(msg.get("tot_sell_qty") or 0),
            "source": "FYERS 5-level (50-level not available)", "ts": _time.time()}


class DepthFeed:
    """FYERS 50-level order book; falls back to 5 levels through the normal price websocket."""

    def __init__(self, *, client_id: str, token: str, on_book: Callable[[dict], Any],
                 fallback: Callable[[list], Any], log: Callable[[str], Any] = print, log_path: str = "") -> None:
        self.client_id, self.token, self.on_book, self.fallback, self.log = client_id, token, on_book, fallback, log
        self.log_path = log_path
        self.ws = None
        self.wanted: list[str] = []
        self.last_data: dict[str, float] = {}
        self.asked_at = 0.0
        self.fell_back: set[str] = set()
        self._stop = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, name="fyers-depth-50", daemon=True).start()

    def _run(self) -> None:
        try:
            from fyers_apiv3.FyersWebsocket.tbt_ws import FyersTbtSocket
            self.ws = FyersTbtSocket(access_token=f"{self.client_id}:{self.token}", write_to_file=False,
                                     log_path=self.log_path or None, on_depth_update=self._on_depth,
                                     on_error=lambda m: self.log(f"50-level depth error: {m}"),
                                     on_error_message=lambda m: self.log(f"50-level depth: {m}"),
                                     on_close=lambda m: self.log(f"50-level depth closed: {m}"),
                                     reconnect=True, diff_only=False)
            self.ws.connect()
            self.log("FYERS 50-level depth websocket started")
        except Exception as exc:
            self.ws = None
            self.log(f"FYERS 50-level depth not available ({str(exc)[:120]}); using 5 levels")
        while not self._stop.is_set():                 # (re)subscribe until data flows; fall back if it never does
            _time.sleep(3)
            now = _time.monotonic()
            for sym in list(self.wanted):
                fresh = now - self.last_data.get(sym, 0) < FALLBACK_AFTER
                if fresh or sym in self.fell_back:
                    continue
                if self.ws is not None and now - self.asked_at < FALLBACK_AFTER:
                    self._ask([sym])
                elif sym not in self.fell_back:
                    self.fell_back.add(sym)
                    self.log(f"{sym}: no 50-level data, showing FYERS' 5-level depth")
                    self.fallback([sym])

    def _ask(self, symbols: list) -> None:
        if self.ws is None:
            return
        try:
            from fyers_apiv3.FyersWebsocket.tbt_ws import SubscriptionModes
            self.ws.subscribe(symbol_tickers=set(symbols), channelNo="1", mode=SubscriptionModes.DEPTH)
            self.ws.switchChannel(resume_channels={"1"}, pause_channels=set())
        except Exception as exc:
            self.log(f"50-level subscribe failed: {str(exc)[:120]}")

    def watch(self, symbols: Iterable[str]) -> None:
        symbols = [s for s in symbols if s]
        if symbols == self.wanted:
            return
        old = set(self.wanted) - set(symbols)
        self.wanted = symbols
        self.asked_at = _time.monotonic()
        if old and self.ws is not None:
            try:
                from fyers_apiv3.FyersWebsocket.tbt_ws import SubscriptionModes
                self.ws.unsubscribe(symbol_tickers=old, channelNo="1", mode=SubscriptionModes.DEPTH)
            except Exception:
                pass
        self._ask(symbols)

    def _on_depth(self, ticker: str, depth: Any) -> None:
        self.last_data[ticker] = _time.monotonic()
        try:
            self.on_book(book_from_tbt(ticker, depth))
        except Exception as exc:
            self.log(f"50-level depth: {str(exc)[:120]}")

    def stop(self) -> None:
        self._stop.set()
        try:
            if self.ws is not None:
                self.ws.close_connection()
        except Exception:
            pass


class Tape:
    """Executed volume per price for today, split into aggressive BUY and SELL, for one symbol."""

    def __init__(self) -> None:
        self.day = None
        self.buy: dict[float, float] = {}
        self.sell: dict[float, float] = {}
        self.prev: dict = {}

    def add(self, q: dict, when: Optional[datetime] = None) -> Optional[tuple[float, float, str]]:
        when = when or datetime.now(IST)
        if self.day != when.date():
            self.day, self.buy, self.sell, self.prev = when.date(), {}, {}, {}
        ltp, vol = q.get("ltp"), q.get("vol")
        prev = self.prev
        self.prev = {"ltp": ltp or prev.get("ltp"), "vol": vol if vol is not None else prev.get("vol"),
                     "bid": q.get("bid") or prev.get("bid"), "ask": q.get("ask") or prev.get("ask"),
                     "side": prev.get("side")}
        if not ltp or vol is None or prev.get("vol") is None:
            return None
        qty = float(vol) - float(prev["vol"])
        if qty <= 0:
            return None
        if prev.get("ask") and ltp >= prev["ask"]:
            side = "buy"
        elif prev.get("bid") and ltp <= prev["bid"]:
            side = "sell"
        elif prev.get("ltp") and ltp != prev["ltp"]:
            side = "buy" if ltp > prev["ltp"] else "sell"
        else:
            side = prev.get("side") or "buy"
        self.prev["side"] = side
        book = self.buy if side == "buy" else self.sell
        p = round(float(ltp), 2)
        book[p] = book.get(p, 0.0) + qty
        return p, qty, side

    def ladder(self, rows: int = 60, va_pct: float = 70.0) -> Optional[dict]:
        """Prices grouped into about `rows` steps: buy / sell / delta per row, POC and the 70% value area."""
        prices = set(self.buy) | set(self.sell)
        if not prices:
            return None
        lo, hi = min(prices), max(prices)
        raw = (hi - lo) / max(1, rows) or 0.05
        mag = 10 ** math.floor(math.log10(raw))
        step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
        base = math.floor(lo / step) * step
        n = int((hi - base) // step) + 1
        buy, sell = [0.0] * n, [0.0] * n
        for p, v in self.buy.items():
            buy[min(n - 1, int((p - base) // step))] += v
        for p, v in self.sell.items():
            sell[min(n - 1, int((p - base) // step))] += v
        tot = [b + s for b, s in zip(buy, sell)]
        poc = max(range(n), key=lambda i: tot[i])
        top = bot = poc
        acc = tot[poc]
        while acc < sum(tot) * va_pct / 100 and (top < n - 1 or bot > 0):
            up = tot[top + 1] if top < n - 1 else -1.0
            dn = tot[bot - 1] if bot > 0 else -1.0
            if up >= dn:
                top, acc = top + 1, acc + up
            else:
                bot, acc = bot - 1, acc + dn
        out = [{"price": round(base + i * step, 2), "buy": buy[i], "sell": sell[i], "delta": buy[i] - sell[i],
                "poc": i == poc, "va": bot <= i <= top} for i in range(n)]
        return {"step": step, "rows": out[::-1], "buy": sum(buy), "sell": sum(sell), "delta": sum(buy) - sum(sell),
                "poc": out[poc]["price"], "vah": round(base + (top + 1) * step, 2), "val": round(base + bot * step, 2)}


def rebuild_tape(path: Path) -> Tape:
    """Today's executed-volume ladder again from the saved ticks (data/ticks/<day>/<symbol>.jsonl)."""
    t = Tape()
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                q = json.loads(line)
            except ValueError:
                continue
            t.add(q, datetime.fromtimestamp(q.get("rx") or 0, IST))
    except OSError:
        pass
    return t


__all__ = ["DepthFeed", "LEVELS", "Tape", "book_from_depth5", "book_from_tbt", "rebuild_tape"]
