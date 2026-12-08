"""Options VOLUME SPIKE scanner (owner 8 Dec 2026). Information only: it never places an order.

What it watches: for each chosen index (owner: NIFTY and SENSEX first), nearest expiry, the strikes around the index
price: CALLS 7 ITM (below ATM) + ATM + 5 OTM (above), PUTS the mirror (7 ITM above, ATM, 5 OTM below). The ladder
follows the index: when ATM moves, the new strikes join.

Candles: 1-minute candles built from the LIVE FYERS feed (every rise of the day's volume = traded quantity). Earlier
minutes come from FYERS history ONCE per option (saved in data/minutes; then today only), so the 5,000 calls a day are
safe. 2 / 3 / 5-minute candles are made from the 1-minute ones (from 09:15, like the chart).

A FINISHED candle is a spike when it passes EVERY filled box (an EMPTY box = that check is skipped):
  1. volume > [x] times the average of the [20] candles before it   ("volume MA")
  2. volume > [x] times the average of the previous [5] candles
  3. option price (close) between Rs [from] and Rs [to]
  4. at least [lots] lots traded in the candle
  5. ignore the first [N] minutes of the day
At least one of the volume boxes (1 or 2) must be filled. A candle whose average is 0 (nothing traded before) is never a
spike: there is nothing to compare it with.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from desk.candles import IST, Candle, finished, local, resample

DEFAULTS: dict = {"indexes": ["NIFTY", "SENSEX"], "itm": 7, "otm": 5, "tfs": [1, 2, 3, 5],
                  "ma_len": 20, "ma_mult": 5.0, "prev_n": 5, "prev_mult": 3.0,
                  "price_min": None, "price_max": None, "min_lots": None, "skip_min": None, "beep": True}
OPTIONAL = ("ma_mult", "prev_mult", "price_min", "price_max", "min_lots", "skip_min")
KEEP_DAYS = 3                    # days of 1-minute candles kept in memory for the averages
MAX_LIST = 600


def _num(v: Any) -> Optional[float]:
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x > 0 else None


def clean_settings(raw: Optional[dict], base: Optional[dict] = None) -> dict:
    """Page / file values -> settings. Empty boxes become None (= that check is skipped)."""
    s = dict(base or DEFAULTS)
    raw = raw or {}
    for k in OPTIONAL:
        if k in raw:
            s[k] = _num(raw[k])
    for k, lo, hi in (("itm", 0, 15), ("otm", 0, 15), ("ma_len", 1, 200), ("prev_n", 1, 200)):
        if k in raw and _num(raw[k]) is not None:
            s[k] = max(lo, min(hi, int(float(raw[k]))))
    if "tfs" in raw:
        tfs = sorted({int(t) for t in raw["tfs"] if str(t).isdigit() and int(t) in (1, 2, 3, 5)})
        s["tfs"] = tfs or [1]
    if "indexes" in raw:
        s["indexes"] = [i for i in raw["indexes"] if isinstance(i, str)] or list(DEFAULTS["indexes"])
    if "beep" in raw:
        s["beep"] = bool(raw["beep"])
    return s


def ladder(strikes: Iterable[float], spot: float, itm: int, otm: int) -> list[tuple[float, str, str]]:
    """(strike, side, place) for the calls and puts around ATM. place = 'ATM', 'ITM 3', 'OTM 2' ..."""
    ks = sorted(set(strikes))
    if not ks or spot is None:
        return []
    a = min(range(len(ks)), key=lambda i: (abs(ks[i] - spot), ks[i]))
    out = [(ks[a], "CE", "ATM"), (ks[a], "PE", "ATM")]
    for n in range(1, itm + 1):
        if a - n >= 0:
            out.append((ks[a - n], "CE", f"ITM {n}"))
        if a + n < len(ks):
            out.append((ks[a + n], "PE", f"ITM {n}"))
    for n in range(1, otm + 1):
        if a + n < len(ks):
            out.append((ks[a + n], "CE", f"OTM {n}"))
        if a - n >= 0:
            out.append((ks[a - n], "PE", f"OTM {n}"))
    return out


WAIT = "wait"                    # not enough earlier candles yet: check this candle again later


def check(candles: list[Candle], s: dict, lot: int = 1, i: Optional[int] = None):
    """Candle i (default: the last) against the candles before it. Returns the ratios when it passes every filled box,
    None when it does not, WAIT when there are not enough earlier candles to compare with yet."""
    if not candles or (s.get("ma_mult") is None and s.get("prev_mult") is None):
        return None
    i = len(candles) - 1 if i is None else i
    c = candles[i]
    if c.volume <= 0:
        return None
    out: dict = {"x_ma": None, "x_prev": None}
    for mult_key, n_key, name in (("ma_mult", "ma_len", "x_ma"), ("prev_mult", "prev_n", "x_prev")):
        mult = s.get(mult_key)
        if mult is None:
            continue
        n = int(s[n_key])
        if i < n:
            return WAIT
        avg = sum(x.volume for x in candles[i - n:i]) / n
        if avg <= 0 or c.volume <= mult * avg:
            return None
        out[name] = c.volume / avg
    if s.get("price_min") is not None and c.close < s["price_min"]:
        return None
    if s.get("price_max") is not None and c.close > s["price_max"]:
        return None
    if s.get("min_lots") is not None and c.volume / max(1, lot) < s["min_lots"]:
        return None
    if s.get("skip_min") is not None:
        t = local(c.ts)
        if (t.hour * 60 + t.minute) - (9 * 60 + 15) < s["skip_min"]:
            return None
    return out


@dataclass
class Watch:
    index: str
    strike: float
    side: str
    place: str
    lot: int


@dataclass
class VolumeScanner:
    folder: Path
    clock: Callable[[], datetime] = lambda: datetime.now(IST)
    settings: dict = field(default_factory=lambda: dict(DEFAULTS))
    minutes: dict = field(default_factory=dict)        # symbol -> [Candle] 1-minute, oldest first
    loaded: set = field(default_factory=set)           # symbols whose earlier minutes are in
    watch: dict = field(default_factory=dict)          # symbol -> Watch (the current ladders)
    spikes: list = field(default_factory=list)         # today's spikes, oldest first
    seen: set = field(default_factory=set)
    _cum: dict = field(default_factory=dict)
    _day: Any = None

    def __post_init__(self) -> None:
        self.folder = Path(self.folder)
        self.lock = threading.RLock()
        try:
            self.settings = clean_settings(json.loads((self.folder / "settings.json").read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError, AttributeError):
            self.settings = dict(DEFAULTS)
        self._load_today()

    # ------------------------------------------------------------------ settings and saved spikes
    def save_settings(self, raw: dict) -> dict:
        with self.lock:
            self.settings = clean_settings(raw, self.settings)
            self.folder.mkdir(parents=True, exist_ok=True)
            (self.folder / "settings.json").write_text(json.dumps(self.settings), encoding="utf-8")
            # today's list is rebuilt with the new boxes at the next scan (candles are still in memory)
            self.spikes, self.seen = [], set()
            try:
                self._day_file(self.clock().date()).unlink()
            except OSError:
                pass
            return self.settings

    def _day_file(self, day) -> Path:
        return self.folder / f"{day.isoformat()}.jsonl"

    def _load_today(self) -> None:
        day = self.clock().date()
        self._day, self.spikes, self.seen = day, [], set()
        try:
            for line in self._day_file(day).read_text(encoding="utf-8").splitlines():
                try:
                    sp = json.loads(line)
                except ValueError:
                    continue
                self.spikes.append(sp)
                self.seen.add(sp["id"])
        except OSError:
            pass

    # ------------------------------------------------------------------ candles
    def load(self, symbol: str, rows: list[Candle]) -> None:
        """Earlier minutes (FYERS history / saved copy) merged with what the live feed already built."""
        with self.lock:
            have = {c.ts: c for c in rows}
            for c in self.minutes.get(symbol, []):
                old = have.get(c.ts)
                if old is None or c.volume >= old.volume:
                    have[c.ts] = c
            self.minutes[symbol] = self._trim(sorted(have.values(), key=lambda c: c.ts))
            self.loaded.add(symbol)

    def _trim(self, rows: list[Candle]) -> list[Candle]:
        days = sorted({local(c.ts).date() for c in rows})[-KEEP_DAYS:]
        return [c for c in rows if local(c.ts).date() in days] if days else rows

    def on_tick(self, symbol: str, q: dict, now: Optional[datetime] = None) -> None:
        if symbol not in self.watch and symbol not in self.minutes:
            return
        ltp, vol = q.get("ltp"), q.get("vol")
        if not ltp:
            return
        prev = self._cum.get(symbol)
        if vol is not None:
            self._cum[symbol] = float(vol)
        add = max(0.0, float(vol) - prev) if vol is not None and prev is not None else 0.0
        now = now or datetime.now(IST)
        if not (now.weekday() < 5 and (9, 15) <= (now.hour, now.minute) <= (15, 29)):
            return
        minute = int(now.timestamp()) // 60 * 60
        with self.lock:
            rows = self.minutes.setdefault(symbol, [])
            if rows and rows[-1].ts == minute:
                c = rows[-1]
                rows[-1] = Candle(c.ts, c.open, max(c.high, ltp), min(c.low, ltp), ltp, c.volume + add)
            elif not rows or rows[-1].ts < minute:
                rows.append(Candle(minute, ltp, ltp, ltp, ltp, add))

    # ------------------------------------------------------------------ ladders
    def set_ladder(self, index: str, strikes_calls: dict, strikes_puts: dict, spot: float, lot: int) -> list[str]:
        """Rebuild one index's ladder; returns its option symbols."""
        s = self.settings
        both = set(strikes_calls) & set(strikes_puts)
        rows = ladder(both, spot, int(s["itm"]), int(s["otm"]))
        with self.lock:
            for sym in [k for k, w in self.watch.items() if w.index == index]:
                del self.watch[sym]
            out = []
            for k, side, place in rows:
                sym = (strikes_calls if side == "CE" else strikes_puts).get(k)
                if sym:
                    self.watch[sym] = Watch(index, k, side, place, lot)
                    out.append(sym)
            return out

    def drop_index(self, index: str) -> None:
        with self.lock:
            for sym in [k for k, w in self.watch.items() if w.index == index]:
                del self.watch[sym]

    def missing_history(self) -> list[str]:
        with self.lock:
            return [s for s in self.watch if s not in self.loaded]

    # ------------------------------------------------------------------ the scan
    def scan(self, now: Optional[datetime] = None, oi_change: Optional[Callable[[Watch, int, int], Any]] = None) \
            -> list[dict]:
        """Check every finished candle of today not checked yet; returns the NEW spikes (also saved to disk)."""
        now = now or self.clock()
        if now.date() != self._day:
            self._load_today()
        now_ts = int(now.timestamp())
        new: list[dict] = []
        with self.lock:
            s = dict(self.settings)
            items = list(self.watch.items())
            data = {sym: list(self.minutes.get(sym, [])) for sym, _ in items}
        for sym, w in items:
            rows = data[sym]
            if not rows or sym not in self.loaded:
                continue                                         # wait for the earlier minutes first
            for tf in s["tfs"]:
                done = finished(resample(rows, tf), tf, now_ts)
                for i, c in enumerate(done):
                    if local(c.ts).date() != now.date():
                        continue
                    key = f"{sym}|{tf}|{c.ts}"
                    if key in self.seen:
                        continue
                    r = check(done, s, w.lot, i)
                    if r == WAIT:
                        continue
                    self.seen.add(key)                           # a finished candle is checked once
                    if r is not None:
                        new.append(self._record(key, sym, w, tf, c, r, oi_change))
        if new:
            new.sort(key=lambda x: (x["t"], x["tf"]))
            with self.lock:
                for sp in new:
                    sp["count"] = 1 + sum(1 for x in self.spikes if x["symbol"] == sp["symbol"] and x["tf"] == sp["tf"])
                    self.spikes.append(sp)
                self.spikes = self.spikes[-MAX_LIST:]
            self.folder.mkdir(parents=True, exist_ok=True)
            with open(self._day_file(now.date()), "a", encoding="utf-8") as fh:
                for sp in new:
                    fh.write(json.dumps(sp) + "\n")
        return new

    def _record(self, key: str, sym: str, w: Watch, tf: int, c: Candle, r: dict, oi_change) -> dict:
        oi = None
        if oi_change is not None:
            try:
                oi = oi_change(w, c.ts, c.ts + tf * 60)
            except Exception:
                oi = None
        return {"id": key, "t": c.ts, "time": local(c.ts).strftime("%H:%M"), "tf": tf, "index": w.index,
                "symbol": sym, "strike": w.strike, "side": w.side, "place": w.place,
                "volume": c.volume, "lots": round(c.volume / max(1, w.lot), 1),
                "x_ma": None if r["x_ma"] is None else round(r["x_ma"], 1),
                "x_prev": None if r["x_prev"] is None else round(r["x_prev"], 1),
                "open": c.open, "close": c.close,
                "chg": round((c.close - c.open) / c.open * 100, 1) if c.open else 0.0,
                "value": round(c.volume * (c.close + c.open) / 2), "oi_chg": oi}

    def payload(self, new: Optional[list] = None) -> dict:
        with self.lock:
            return {"type": "volscan", "settings": self.settings, "spikes": self.spikes[-MAX_LIST:],
                    "new": [x["id"] for x in (new or [])], "watching": len(self.watch),
                    "ready": sum(1 for s in self.watch if s in self.loaded)}


__all__ = ["DEFAULTS", "WAIT", "VolumeScanner", "Watch", "check", "clean_settings", "ladder"]
