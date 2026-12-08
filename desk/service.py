"""The options desk server: FYERS login, the data loop, and the fast link to the page (this PC only).

Loop (for the index on the screen):
  * every 10 s   FYERS option chain (nearest expiry, 20 strikes each side) -> Snapshot (one kept per minute on disk)
                 -> every panel's numbers -> pushed to the page;
  * every minute 1-minute candles of the futures, the index and the ATM call / put (FYERS history);
  * live         FYERS price websocket: futures, index, ATM call and put -> page + tick recorder (data/ticks).
The page talks to this program over a websocket on 127.0.0.1 with a secret key and an origin check.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import socket
import threading
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

from desk.analytics import (TrapBook, chain_table, hedging, lakh, oi_marks, option_maths, options_saying, pricing,
                            realized_vol, summary)
from desk.candles import IST, Candle, local, resample
from desk.chain import Snapshot, SnapshotStore, parse
from desk.flow import (avg_daily_move, bollinger, buy_sell, day_levels, day_profile, divergences, ema, split_volume,
                       vwap, vwap_bands)
from desk.fyers import (INDEXES, Budget, DailyLimit, Fyers, auth_code_from, clear_token, credentials, data_dir, exchange_code, load_master,
                        login_url, nearest_contracts, save_token, saved_token, write_env)

LOGIN_WORDS = ("token", "authenticat", "unauthor", "'code': -8,", "'code': -15,", "'code': -16,", "'code': -17,",
               "invalid app id")


def login_problem(exc: Exception) -> bool:
    """FYERS refused because the login (token) is no longer valid: the page must ask for a fresh login."""
    text = str(exc).lower()
    return any(w in text for w in LOGIN_WORDS)
from desk.bigtrades import BigTrades
from desk.depth import DepthFeed, Tape, rebuild_tape
from desk.smc import smc
from desk.ticks import TickRecorder
from desk.volscan import VolumeScanner, Watch

WEB = Path(__file__).resolve().parent / "web"
LIB = Path(__file__).resolve().parents[1] / "static" / "lightweight-charts" / "lightweight-charts.standalone.production.js"
# owner 4 Dec 2026: big trades on FUTURES only from this many units (NIFTY 650 = 10 lots, SENSEX 600 = 30 lots)
BIG_FUT_QTY = {"NIFTY": 650, "SENSEX": 600, "BANKNIFTY": 300}
CHAIN_EVERY = 60.0          # FYERS allows only 5,000 calls a day (26 Nov 2026): the chain once a minute
BARS_REST_EVERY = 900.0     # candles come from the live price feed; FYERS history only every 15 minutes to correct
CHAIN_STRIKES = 20


def free_port(start: int = 8800) -> int:
    for port in range(start, start + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("no free port")


@dataclass
class View:
    index: str = "NIFTY"
    instrument: str = "INDEX"        # INDEX (spot, default: owner 25 Nov), FUT (near) or NEXT (next month)
    tf: int = 5
    each_side: int = 8
    ema1: int = 9
    ema2: int = 21
    strike: Optional[float] = None   # None = ATM (follows the price)
    book: str = "FUT"                # order book / traded volume of: FUT (near future), NEXT, CE, PE (ATM)


@dataclass
class Market:
    index: str
    lot: int = 1
    expiry: Optional[date] = None
    future: Optional[str] = None
    next_future: Optional[str] = None
    calls: dict = field(default_factory=dict)
    puts: dict = field(default_factory=dict)
    fut_min: list = field(default_factory=list)
    idx_min: list = field(default_factory=list)
    nxt_min: list = field(default_factory=list)       # next month's future (line on the spot chart)
    week_base: dict = field(default_factory=dict)     # "strike|side" -> OI (lots) at the previous expiry's close
    week_tried: set = field(default_factory=set)
    future_expiry: Optional[date] = None
    opt_min: dict = field(default_factory=dict)       # symbol -> [Candle]
    series: list = field(default_factory=list)        # minute snapshots of today (last one = latest)
    book: TrapBook = field(default_factory=TrapBook)
    leans: list = field(default_factory=list)         # (ts, lean)
    last: Optional[dict] = None


class DeskService:
    def __init__(self, *, folder: Optional[Path] = None, client: Any = None,
                 master_loader: Optional[Callable[[str, date], dict]] = None, start_feed: bool = True,
                 port: Optional[int] = None, clock: Callable[[], datetime] = lambda: datetime.now(IST)) -> None:
        self.folder = Path(folder or data_dir())
        self.key = secrets.token_urlsafe(18)
        self.port = port or free_port()
        self.clock = clock
        self.client = client
        self.master_loader = master_loader or (lambda name, d: load_master(name, d))
        self.start_feed = start_feed
        self.store = SnapshotStore(self.folder / "chain")
        self.ticks = TickRecorder(self.folder / "ticks")
        self.big = BigTrades(self.folder / "bigtrades")
        self._cum_vol: dict[str, float] = {}
        self._last_rest = 0.0
        self.limited = False
        self.last_ltp: dict[str, float] = {}
        self.totals: dict[str, tuple] = {}                 # symbol -> (total buy qty, total sell qty) from FYERS
        self.settings = self._load_settings()
        self.depth = None
        self.books: dict[str, dict] = {}
        self.tapes: dict[str, Tape] = {}
        self._book_dirty = False
        self._next_tape = 0.0
        self.view = View()
        self.markets: dict[str, Market] = {}
        self.lock = threading.RLock()
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.queues: set = set()
        self.feed = None
        self.log: list[str] = []
        self.status = "waiting for login"
        self._next_bars = 0.0
        self._threads = False
        self.scanner = VolumeScanner(self.folder / "volscan", clock=self.clock)
        self._scan_plan_at = 0.0
        self._scan_minute: Optional[int] = None
        self._scan_spots: set = set()
        self._spot_asked: dict = {}
        self._view_syms: set = set()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?k={self.key}"

    def note(self, text: str) -> None:
        self.log = ([f"{self.clock():%H:%M:%S} {text}"] + self.log)[:60]

    # ------------------------------------------------------------------ login
    def try_saved_login(self) -> bool:
        creds = credentials()
        token = saved_token(self.folder, creds["client_id"])
        if self.client is None and creds["client_id"] and token:
            self.connect(creds["client_id"], token)
        return self.client is not None

    def connect(self, client_id: str, token: str) -> None:
        self.client = Fyers(client_id, token)
        if self.start_feed:
            from desk.feed import Feed
            self.feed = Feed(client_id=client_id, token=token, client=self.client, on_quote=self._on_tick,
                             log=self.note, log_path=str(self.folder / "logs"),
                             can_rest=lambda: not self.limited and Budget.left() > 1000, on_depth=self._on_book)
            self.feed.start()
            self.depth = DepthFeed(client_id=client_id, token=token, on_book=self._on_book,
                                   fallback=lambda syms: self.feed.subscribe_depth(syms), log=self.note,
                                   log_path=str(self.folder / "logs"))
            self.depth.start()
        self.status = "connected"
        self.note("FYERS connected")

    def logout(self, why: str) -> None:
        """The FYERS login stopped working (new day, or logged out elsewhere): forget it and show the login box."""
        self.client = None
        if self.feed:
            self.feed.stop()
            self.feed = None
        clear_token(self.folder)
        self.markets.clear()
        self.status = "please log in to FYERS again"
        self.note(f"FYERS login no longer valid ({why[:120]}); please log in again")
        self.broadcast(self.login_info())

    def login_info(self) -> dict:
        c = credentials()
        info = {"type": "login", "logged_in": self.client is not None, "has_app": bool(c["client_id"]),
                "client_id": c["client_id"], "redirect": c["redirect_uri"]}
        if c["client_id"] and c["secret_key"] and self.client is None:
            try:
                info["url"] = login_url(c)
            except Exception as exc:
                info["error"] = f"login link: {exc}"
        return info

    def authorize(self, pasted: str) -> dict:
        c = credentials()
        token = exchange_code(c, auth_code_from(pasted))
        save_token(token, self.folder)
        self.connect(c["client_id"], token)
        return {"type": "result", "op": "authorize", "ok": True, "msg": "Logged in to FYERS"}

    # ------------------------------------------------------------------ market data
    def market(self, index: str) -> Market:
        if index not in self.markets:
            info = INDEXES[index]
            today = self.clock().date()
            c = nearest_contracts(self.master_loader(info.master, today), info.underlying, today)
            m = Market(index, c.lot_size, c.expiry, c.future, c.next_future, c.calls, c.puts)
            m.future_expiry = c.future_expiry
            m.week_base = self._load_week(index, c.expiry)
            m.series = self.store.series(index, today)
            for a, b in zip(m.series, m.series[1:]):
                m.book.update(a, b)
            self.markets[index] = m
            self.note(f"{info.label}: expiry {c.expiry}, lot {c.lot_size}, future {c.future}, "
                      f"{len(m.series)} saved minutes today")
        return self.markets[index]

    def refresh_chain(self, index: str) -> Snapshot:
        m = self.market(index)
        now = self.clock()
        snap = parse(self.client.option_chain(INDEXES[index].spot, CHAIN_STRIKES), index=index, lot_size=m.lot,
                     now=now)
        minute = snap.ts // 60
        if m.series and m.series[-1].ts // 60 == minute:
            m.series[-1] = snap
        else:
            if len(m.series) >= 2:
                m.book.update(m.series[-2], m.series[-1])          # the finished minute
            m.series.append(snap)
        self.store.put(snap)
        return snap

    # ------------------------------------------------------------------ candles: saved copy + live feed + FYERS
    def _min_path(self, sym: str) -> Path:
        return self.folder / "minutes" / (sym.replace(":", "_").replace("/", "_") + ".json")

    def _load_min(self, sym: str) -> list:
        try:
            return [Candle(*r) for r in json.loads(self._min_path(sym).read_text(encoding="utf-8"))]
        except (OSError, ValueError, TypeError):
            return []

    def _save_min(self, sym: str, rows: list) -> None:
        cutoff = int((datetime.now(IST) - timedelta(days=8)).timestamp())
        p = self._min_path(sym)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps([[c.ts, c.open, c.high, c.low, c.close, c.volume] for c in rows if c.ts >= cutoff]),
                     encoding="utf-8")

    def _fetch_min(self, sym: str, days: int, have: list) -> list:
        """FYERS history only for what the saved copy lacks: 6 days the first time, then today only."""
        today = self.clock().date()
        saved = {c.ts: c for c in (have or self._load_min(sym))}
        older = any(local(t).date() < today for t in saved)
        start = today if (older and days > 0) or days == 0 else today - timedelta(days=days)
        got = self.client.minutes(sym, start, today)
        saved.update({c.ts: c for c in got})
        rows = sorted(saved.values(), key=lambda c: c.ts)
        self._save_min(sym, rows)
        return rows

    def refresh_bars(self, index: str, options_only: bool = False) -> None:
        m = self.market(index)
        info = INDEXES[index]
        if not options_only:
            if m.future:
                m.fut_min = self._fetch_min(m.future, 6, m.fut_min)
            m.idx_min = self._fetch_min(info.spot, 6, m.idx_min)
            if m.next_future:
                m.nxt_min = self._fetch_min(m.next_future, 6, m.nxt_min)
        for sym in self.atm_symbols(index):
            if sym and (not options_only or sym not in m.opt_min):
                m.opt_min[sym] = self._fetch_min(sym, 0, m.opt_min.get(sym, []))

    def load_saved(self, index: str) -> None:
        """Show what is saved on this PC straight away (no FYERS call)."""
        m = self.market(index)
        if not m.idx_min:
            m.idx_min = self._load_min(INDEXES[index].spot)
        if m.future and not m.fut_min:
            m.fut_min = self._load_min(m.future)
        if m.next_future and not m.nxt_min:
            m.nxt_min = self._load_min(m.next_future)

    def _live_candle(self, symbol: str, q: dict) -> None:
        """Every live price builds the current 1-minute candle (no FYERS REST call needed)."""
        m = self.markets.get(self.view.index)
        ltp = q.get("ltp")
        if not m or not ltp:
            return
        if symbol == INDEXES[self.view.index].spot:
            name = "idx_min"
        elif symbol == m.future:
            name = "fut_min"
        elif symbol == m.next_future:
            name = "nxt_min"
        elif symbol in m.opt_min:
            name = None
        else:
            return
        rows = getattr(m, name) if name else m.opt_min[symbol]
        vol, prev = q.get("vol"), self._cum_vol.get(symbol)
        if vol is not None:
            self._cum_vol[symbol] = vol
        add = max(0.0, float(vol) - float(prev)) if vol is not None and prev is not None else 0.0
        now = datetime.now(IST)
        if not (now.weekday() < 5 and time(9, 15) <= now.time() < time(15, 30)):
            return
        minute = int(now.timestamp()) // 60 * 60
        with self.lock:
            if rows and rows[-1].ts == minute:
                c = rows[-1]
                rows[-1] = Candle(c.ts, c.open, max(c.high, ltp), min(c.low, ltp), ltp, c.volume + add)
            elif not rows or rows[-1].ts < minute:
                rows.append(Candle(minute, ltp, ltp, ltp, ltp, add))

    # ------------------------------------------------------------------ Week column (OI since the series began)
    def week_file(self, index: str, expiry) -> Path:
        return self.folder / "week" / f"{index}_{expiry}.json"

    def _load_week(self, index: str, expiry) -> dict:
        try:
            return json.loads(self.week_file(index, expiry).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def fill_week(self, index: str, budget: int = 3) -> int:
        """OI at the close of the previous expiry (= expiry - 7 days, or the trading day before it) for the strikes
        on the screen, a few symbols per call (FYERS daily candles with OI), saved on the PC for the whole series."""
        m = self.market(index)
        snap = m.series[-1] if m.series else None
        if not snap or not m.expiry or not hasattr(self.client, "daily_oi"):
            return 0
        base_day = m.expiry - timedelta(days=7)
        wanted = []
        for r in chain_table(snap, None, self.view.each_side + 2):
            for side, book in (("call", m.calls), ("put", m.puts)):
                key = f"{r['strike']:g}|{side}"
                sym = book.get(r["strike"])
                if sym and key not in m.week_base and key not in m.week_tried:
                    wanted.append((key, sym))
        done = 0
        for key, sym in wanted[:budget]:
            m.week_tried.add(key)
            try:
                days = self.client.daily_oi(sym, base_day - timedelta(days=30), self.clock().date())
            except Exception as exc:
                if login_problem(exc):
                    raise
                if len(m.week_tried) <= budget:
                    self.note(f"Week column: FYERS daily OI not available ({str(exc)[:100]})")
                continue
            before = [oi for d, oi in days if d <= base_day]
            m.week_base[key] = (before[-1] if before else 0.0) / max(1, m.lot)
            done += 1
        if done:
            path = self.week_file(index, m.expiry)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(m.week_base), encoding="utf-8")
        return done

    def atm_symbols(self, index: str) -> tuple[Optional[str], Optional[str]]:
        m = self.market(index)
        snap = m.series[-1] if m.series else None
        k = self.view.strike or (snap.atm if snap else None)
        if k is None:
            return None, None
        return m.calls.get(k), m.puts.get(k)

    # ------------------------------------------------------------------ payloads
    def analytics(self, index: str) -> dict:
        m = self.market(index)
        if not m.series:
            return {"type": "analytics", "index": index, "empty": True}
        snap = m.series[-1]
        before15 = next((s for s in reversed(m.series) if s.ts <= snap.ts - 15 * 60), None)
        at_open = m.series[0]
        saying = options_saying(snap, before15)
        if not m.leans or m.leans[-1][1] != saying["lean"]:
            m.leans.append((snap.ts, saying["lean"]))
        traps = m.book.report(snap)
        hedge = hedging(snap)
        s = summary(snap, self.clock())
        avg_move = avg_daily_move(m.fut_min or m.idx_min, self.clock().date())
        marks = oi_marks(m.series)
        marks += [{"ts": ts, "kind": "lean", "text": f"{datetime.fromtimestamp(ts, IST):%H:%M} LEAN {lean}"}
                  for ts, lean in m.leans]
        marks += [{"ts": r["biggest_ts"], "kind": "trapped",
                   "text": f"{datetime.fromtimestamp(r['biggest_ts'], IST):%H:%M} TRAPPED: the biggest block of "
                           f"{r['option'].lower()} {r['who']} at {r['strike']:,.0f} was built around here, at about "
                           f"{r['biggest_px']}. It is now {r['now']}, so that side is "
                           f"{r['under_water'] * 100:.0f}% under water on what it "
                           f"{'paid' if r['who'] == 'buyers' else 'sold'}."}
                  for r in traps["rows"][:3] if r["biggest_ts"]]
        levels = []
        if s["call_wall"]:
            levels.append({"price": s["call_wall"], "kind": "call_wall",
                           "title": "call wall"})
        if s["put_wall"]:
            levels.append({"price": s["put_wall"], "kind": "put_wall", "title": "put wall"})
        if hedge.get("heaviest"):
            levels.append({"price": hedge["heaviest"], "kind": "hedging",
                           "title": f"heaviest hedging {hedge['heaviest']:,.0f}"})
        for r in traps["rows"][:4]:
            levels.append({"price": r["strike"], "kind": "trapped",
                           "title": f"trapped {r['option'].lower()} {r['who']} {r['lots']:,} lots, "
                                    f"{r['under_water'] * 100:.0f}% down"})
        ce, pe = self.atm_symbols(index)
        a = snap.row(snap.atm) if snap.atm else None
        px = snap.forward or snap.spot or 0.0
        out = {
            "type": "analytics", "index": index, "ts": snap.ts, "expiry": snap.expiry, "lot": m.lot,
            "summary": s, "saying": saying,
            "chain": chain_table(snap, before15, self.view.each_side, m.week_base),
            "week_from": (m.expiry - timedelta(days=7)).isoformat() if m.expiry else None,
            "trapped": traps, "maths": option_maths(snap, before15, at_open, avg_move), "hedging": hedge,
            "oi_series": [{"time": x.ts, "calls": sum(r.call.oi_change for r in x.rows),
                           "puts": sum(r.put.oi_change for r in x.rows)} for x in m.series],
            "profile": [{"strike": r.strike, "call_oi": r.call.oi, "put_oi": r.put.oi, "call_ch": r.call.oi_change,
                         "put_ch": r.put.oi_change,
                         "call_dex": (r.call.delta or 0) * r.call.oi, "put_dex": (r.put.delta or 0) * r.put.oi,
                         "call_gex": (r.call.gamma or 0) * r.call.oi * snap.lot_size * px * px * 0.01,
                         "put_gex": (r.put.gamma or 0) * r.put.oi * snap.lot_size * px * px * 0.01}
                        for r in snap.rows],
            "pricing": self._pricing(m, snap, at_open, saying["lean"]),
            "marks": sorted(marks, key=lambda x: x["ts"]), "levels": levels,
            "live": {"future": m.future, "atm": snap.atm, "ce": ce, "pe": pe,
                     "ce_ltp": a.call.ltp if a else None, "pe_ltp": a.put.ltp if a else None,
                     "forward": snap.forward, "spot": snap.spot},
            "history_minutes": len(m.series), "strikes_read": len(snap.rows), "log": self.log[:30],
        }
        m.last = out
        return out

    def _pricing(self, m: Market, snap: Snapshot, at_open: Snapshot, lean: str) -> dict:
        today = self.clock().date()
        idx_today = [c.close for c in m.idx_min if local(c.ts).date() == today][-61:]
        fut = m.fut_min[-1].close if m.fut_min else None
        spot = snap.spot or (m.idx_min[-1].close if m.idx_min else None)
        fexp = int(datetime.combine(m.future_expiry, datetime.min.time(), IST).replace(hour=15, minute=30).timestamp()) \
            if m.future_expiry else None
        try:
            return pricing(snap, fut_price=fut, spot=spot, fut_expiry_ts=fexp, at_open=at_open,
                           realized=realized_vol(idx_today), lean=lean, now_ts=snap.ts)
        except Exception as exc:                       # never let this box break the page
            return {"ready": False, "error": str(exc)[:120]}

    def bars(self, index: str) -> dict:
        m = self.market(index)
        v = self.view
        use_next = v.instrument == "NEXT" and bool(m.nxt_min)
        use_fut = use_next or (v.instrument == "FUT" and bool(m.fut_min)) or not m.idx_min
        mins = m.nxt_min if use_next else m.fut_min if use_fut else m.idx_min
        if not use_fut and m.fut_min:            # index has no volume: use the futures' (owner rule)
            fv = {c.ts: c.volume for c in m.fut_min}
            mins = [Candle(c.ts, c.open, c.high, c.low, c.close, fv.get(c.ts, 0.0)) for c in mins]
        bars = resample(mins, v.tf) if v.tf > 1 else [c for c in resample(mins, 1)]
        flow = buy_sell(bars)
        bull_pv = bear_pv = bull_v = bear_v = 0.0
        day = None
        bvw, svw = [], []
        for c, r in zip(bars, flow["rows"]):
            if local(c.ts).date() != day:
                day, bull_pv, bear_pv, bull_v, bear_v = local(c.ts).date(), 0.0, 0.0, 0.0, 0.0
            tp = (c.high + c.low + c.close) / 3
            bull_pv, bull_v = bull_pv + tp * r["bull"], bull_v + r["bull"]
            bear_pv, bear_v = bear_pv + tp * r["bear"], bear_v + r["bear"]
            bvw.append(bull_pv / bull_v if bull_v else None)
            svw.append(bear_pv / bear_v if bear_v else None)
        closes = [c.close for c in bars]
        today = self.clock().date()
        today_bars = [r for c, r in zip(bars, flow["rows"]) if local(c.ts).date() == today]
        bull_day = sum(r["bull"] for r in today_bars)
        bear_day = sum(r["bear"] for r in today_bars)
        sym = (m.next_future if use_next else m.future if use_fut else INDEXES[index].spot) or INDEXES[index].spot

        def line_of(rows: list) -> list:
            return [[c.ts, c.close] for c in resample(rows, v.tf)] if rows else []
        ce, pe = self.atm_symbols(index)
        opt = {}
        for key, s in (("ce", ce), ("pe", pe)):
            if s and s in m.opt_min:
                opt[key] = {"symbol": s, "bars": [_bar(c) for c in resample(m.opt_min[s], v.tf)],
                            "big": self.big.today({s})}
        return {"type": "bars", "index": index, "symbol": sym, "tf": v.tf, "instrument": v.instrument,
                "bars": [_bar(c) for c in bars], "vwap": vwap(bars), "bull_vwap": bvw, "bear_vwap": svw,
                "vwap_bands": vwap_bands(bars), "bb": bollinger(closes),
                "ema1": ema(closes, v.ema1), "ema2": ema(closes, v.ema2), "ema_len": [v.ema1, v.ema2],
                "flow": {k: flow[k] for k in ("today", "this_candle", "share_day", "share_20", "ratio", "avg",
                                              "above_avg")},
                "flow_rows": [{"time": r["time"], "net": r["net"], "cum": r["cum"], "avg": r["avg"],
                               "bull": r["bull"], "bear": r["bear"]} for r in flow["rows"]],
                "divergences": divergences(bars, flow["rows"]),
                "levels": day_levels(mins, today), "bull_day": bull_day, "bear_day": bear_day, "options": opt,
                "smc": smc(bars), "vp_day": day_profile(mins, today), "futures": self.futures_info(m),
                "big_fut_qty": self.settings["big_fut_qty"].get(index),
                "big": self._big_for_chart(m, sym, use_fut),
                "near": {"symbol": m.future, "line": line_of(m.fut_min)},
                "next": {"symbol": m.next_future, "line": line_of(m.nxt_min)}}

    # ------------------------------------------------------------------ owner settings kept on the PC
    def _settings_path(self) -> Path:
        return self.folder / "settings.json"

    def _load_settings(self) -> dict:
        out = {"big_fut_qty": dict(BIG_FUT_QTY)}
        try:
            saved = json.loads(self._settings_path().read_text(encoding="utf-8"))
            out["big_fut_qty"].update({k: int(v) for k, v in saved.get("big_fut_qty", {}).items()})
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        return out

    def save_settings(self, changes: dict) -> None:
        for k, v in (changes.get("big_fut_qty") or {}).items():
            if k in INDEXES and int(v) > 0:
                self.settings["big_fut_qty"][k] = int(v)
        self._settings_path().parent.mkdir(parents=True, exist_ok=True)
        self._settings_path().write_text(json.dumps(self.settings), encoding="utf-8")

    def big_enough(self, t: dict) -> bool:
        """Futures: at least the owner's quantity for that index; options: Rs 50 lakh (the recording threshold)."""
        sym = t.get("symbol", "")
        if not sym.endswith("FUT"):
            return True
        name = sym.split(":")[-1]
        index = next((k for k in sorted(INDEXES, key=len, reverse=True) if name.startswith(k)), None)
        return t.get("qty", 0) >= self.settings["big_fut_qty"].get(index, 0)

    def _big_for_chart(self, m: Market, sym: str, use_fut: bool) -> list[dict]:
        """Big trades to draw on the main chart: the future's own (on a future chart, at the trade price), or the near
        future's placed at the index price of that moment (on the spot chart)."""
        if use_fut:
            return [dict(t, y=t["price"]) for t in self.big.today({sym}) if self.big_enough(t)]
        return [dict(t, y=t["spot"]) for t in self.big.today({m.future}) if t.get("spot") and self.big_enough(t)]

    def futures_info(self, m: Market) -> dict:
        """Names for the chart dropdown: near and next month futures, days left on the near one."""
        def month(sym):
            name = (sym or "").split(":")[-1]
            return name[-6:-3] if name.endswith("FUT") else ""
        days = (m.future_expiry - self.clock().date()).days if m.future_expiry else None
        return {"near": {"symbol": m.future, "month": month(m.future), "days_left": days},
                "next": {"symbol": m.next_future, "month": month(m.next_future)}}

    # ------------------------------------------------------------------ live ticks
    # ------------------------------------------------------------------ order book (open) and traded volume (executed)
    def book_symbol(self) -> Optional[str]:
        m = self.markets.get(self.view.index)
        if not m:
            return None
        if self.view.book == "NEXT":
            return m.next_future or m.future
        if self.view.book in ("CE", "PE"):
            ce, pe = self.atm_symbols(self.view.index)
            return ce if self.view.book == "CE" else pe
        return m.future

    def tape(self, symbol: str) -> Tape:
        if symbol not in self.tapes:
            self.tapes[symbol] = rebuild_tape(self.ticks.path(symbol, datetime.now(IST)))
        return self.tapes[symbol]

    def _on_book(self, book: dict) -> None:
        self.books[book["symbol"]] = book
        if book["symbol"] == self.book_symbol():
            self._book_dirty = True

    def book_payload(self, with_tape: bool) -> Optional[dict]:
        sym = self.book_symbol()
        if not sym:
            return None
        book = self.books.get(sym)
        if book and sym in self.totals:                  # FYERS' real day totals (the 5-level book has none)
            book = dict(book, tbq=self.totals[sym][0], tsq=self.totals[sym][1], totals="FYERS")
        out = {"type": "book", "index": self.view.index, "symbol": sym, "which": self.view.book, "book": book}
        if with_tape:
            out["tape"] = self.tape(sym).ladder()
        return out

    def _on_tick(self, symbol: str, q: dict) -> None:
        try:
            self.scanner.on_tick(symbol, q)
        except Exception:
            pass
        if symbol not in self._view_syms and (symbol in self.scanner.watch or symbol in self._scan_spots):
            if q.get("ltp"):                               # scanner-only symbol: no page tick, no recording
                self.last_ltp[symbol] = q["ltp"]
            return
        self.ticks.add(symbol, q)
        if q.get("tbq") or q.get("tsq"):
            self.totals[symbol] = (float(q.get("tbq") or 0), float(q.get("tsq") or 0))
        if symbol == self.book_symbol() or symbol in self.tapes:
            try:
                self.tape(symbol).add(q)
            except Exception:
                pass
        try:
            self._live_candle(symbol, q)
        except Exception:
            pass
        if q.get("ltp"):
            self.last_ltp[symbol] = q["ltp"]
        try:
            m = self.markets.get(self.view.index)
            spot = self.last_ltp.get(INDEXES[self.view.index].spot)
            t = self.big.on_tick(symbol, q, spot)
            if t and m and self.big_enough(t):
                self.broadcast({"type": "bigtrade", **t})
        except Exception:
            pass
        self.broadcast({"type": "tick", "symbol": symbol, "ltp": q.get("ltp"), "rx": q.get("rx")})

    # ------------------------------------------------------------------ volume spike scanner (owner 8 Dec 2026)
    def _scan_spot(self, index: str, demo: bool) -> Optional[float]:
        """The index price for the ladder: live price, else today's candle / chain, else one FYERS quote a minute."""
        spot_sym = INDEXES[index].spot
        if self.last_ltp.get(spot_sym):
            return self.last_ltp[spot_sym]
        m = self.markets.get(index)
        today = self.clock().date()
        if demo:
            rows = self.client.minutes(spot_sym, today, today)
            return rows[-1].close if rows else None
        if m and m.idx_min and local(m.idx_min[-1].ts).date() == today:
            return m.idx_min[-1].close
        if m and m.series and m.series[-1].spot:
            return m.series[-1].spot
        mono = _time.monotonic()
        if self.limited or Budget.left() <= 300 or mono - self._spot_asked.get(index, -1e9) < 60:
            return None
        self._spot_asked[index] = mono
        q = self.client.quotes([spot_sym]).get(spot_sym)
        if q and q.get("ltp"):
            self.last_ltp[spot_sym] = q["ltp"]
            return q["ltp"]
        return None

    def _oi_change(self, w: Watch, t0: int, t1: int) -> Optional[float]:
        """OI change (lots) of that option over the candle, from the chain snapshots (about one a minute, only for
        the index shown on the page). None when there is no snapshot pair."""
        m = self.markets.get(w.index)
        if not m or not m.series:
            return None
        a = next((x for x in reversed(m.series) if x.ts <= t0 + 30), None)
        b = next((x for x in reversed(m.series) if x.ts <= t1 + 30), None)
        if a is None or b is None or a is b:
            return None
        ra, rb = a.row(w.strike), b.row(w.strike)
        if not ra or not rb:
            return None
        la, lb = (ra.call, rb.call) if w.side == "CE" else (ra.put, rb.put)
        return round(lb.oi - la.oi)

    def scan_step(self) -> None:
        """Called every half second by the desk loop: ladders every 10 s, earlier minutes for new options (3 at a
        time, once each), the scan once a minute (2 s after the minute ends)."""
        if self.client is None:
            return
        sc = self.scanner
        demo = getattr(self.client, "fake_book", None) is not None
        mono = _time.monotonic()
        if mono >= self._scan_plan_at:
            self._scan_plan_at = mono + 10
            wanted = []
            for idx in INDEXES:
                if idx not in sc.settings["indexes"]:
                    sc.drop_index(idx)
                    continue
                try:
                    with self.lock:
                        m = self.market(idx)
                except Exception as exc:
                    self.note(f"volume scanner {idx}: {str(exc)[:120]}")
                    continue
                self._scan_spots.add(INDEXES[idx].spot)
                wanted.append(INDEXES[idx].spot)
                spot = self._scan_spot(idx, demo)
                if spot:
                    wanted += sc.set_ladder(idx, m.calls, m.puts, spot, m.lot)
            if self.feed:
                self.feed.subscribe(wanted)
        can_rest = demo or (not self.limited and Budget.left() > 300)
        for sym in sc.missing_history()[:3]:
            if not can_rest:
                sc.load(sym, self._load_min(sym))
                continue
            try:
                sc.load(sym, self._fetch_min(sym, 6, []))
            except DailyLimit:
                self.limited = True
                sc.load(sym, self._load_min(sym))
                break
            except Exception as exc:
                if login_problem(exc):
                    raise
                sc.load(sym, self._load_min(sym))
        now = self.clock()
        minute = int(now.timestamp()) // 60
        if minute != self._scan_minute and now.second >= 2:
            self._scan_minute = minute
            if demo:                                           # pretend market: no live feed, candles from the demo
                today = now.date()
                for sym in list(sc.watch):
                    sc.load(sym, self.client.minutes(sym, today, today))
            new = sc.scan(now, self._oi_change)
            self.broadcast(sc.payload(new))

    # ------------------------------------------------------------------ link to the page
    def broadcast(self, msg: dict) -> None:
        loop = self.loop
        if loop is None or not self.queues:
            return
        text = json.dumps(msg, default=str)
        for q in list(self.queues):
            try:
                loop.call_soon_threadsafe(q.put_nowait, text)
            except Exception:
                pass

    def handle(self, msg: dict) -> list[dict]:
        op = msg.get("op")
        if op == "login_info":
            return [self.login_info()]
        if op == "save_app":
            write_env({"FYERS_CLIENT_ID": msg.get("client_id", "").strip(),
                       "FYERS_SECRET_KEY": msg.get("secret", "").strip(),
                       "FYERS_REDIRECT_URI": msg.get("redirect", "").strip()})
            return [self.login_info()]
        if op == "authorize":
            try:
                return [self.authorize(msg.get("url", "")), self.login_info()]
            except Exception as exc:
                return [{"type": "result", "op": "authorize", "ok": False, "msg": f"Login failed: {exc}"}]
        if op == "volscan":
            if isinstance(msg.get("settings"), dict):
                self.scanner.save_settings(msg["settings"])
                self._scan_plan_at, self._scan_minute = 0.0, None        # new ladders + rescan of today now
            return [self.scanner.payload()]
        if op == "settings":
            self.save_settings(msg)
            with self.lock:
                return [self.bars(self.view.index)] if self.client is not None else []
        if op == "view":
            with self.lock:
                for k in ("index", "instrument", "tf", "each_side", "ema1", "ema2", "strike", "book"):
                    if k in msg:
                        setattr(self.view, k, msg[k])
                if self.client is None:
                    return [self.login_info()]
                self._next_bars = 0.0
                out, problems = [], []
                idx = self.view.index
                try:
                    self.market(idx)
                    self.load_saved(idx)
                except Exception as exc:
                    return [{"type": "result", "op": "view", "ok": False, "msg": f"{exc}"}]
                m = self.markets[idx]
                for step in (lambda: None if m.fut_min and m.idx_min and self._today_in(m.idx_min)
                             else self.refresh_bars(idx),
                             lambda: self.refresh_bars(idx, options_only=True),
                             lambda: None if m.series else self.refresh_chain(idx)):
                    try:
                        step()
                    except DailyLimit as exc:
                        self.limited = True
                        problems.append(str(exc))
                        break
                    except Exception as exc:
                        if login_problem(exc):
                            self.logout(str(exc))
                            return [self.login_info()]
                        problems.append(str(exc)[:160])
                for make in (self.bars, self.analytics):
                    try:
                        out.append(make(idx))
                    except Exception as exc:
                        problems.append(f"{make.__name__}: {str(exc)[:120]}")
                if problems:
                    self.status = "problem: " + problems[0]
                    out.append({"type": "status", "status": self.status_text()})
                self._subscribe()
                out.append(self.scanner.payload())
                try:
                    payload = self.book_payload(True)
                    if payload:
                        out.append(payload)
                except Exception:
                    pass
                return out
        return [{"type": "result", "op": op, "ok": False, "msg": "unknown command"}]

    def _today_in(self, rows: list) -> bool:
        return bool(rows) and local(rows[-1].ts).date() == self.clock().date()

    def status_text(self) -> str:
        used = Budget.used()
        if self.limited or Budget.left() <= 0:
            return (f"FYERS daily limit reached (5,000 calls) - live prices continue, the rest is saved data until "
                    f"tomorrow · calls today {used:,}")
        return f"{self.status} · FYERS calls today {used:,} / 5,000"

    def _subscribe(self) -> None:
        if not self.feed:
            return
        m = self.markets.get(self.view.index)
        syms = [INDEXES[self.view.index].spot] + ([m.future] if m and m.future else []) + \
               ([m.next_future] if m and m.next_future else []) + \
               [s for s in self.atm_symbols(self.view.index) if s]
        book = self.book_symbol()
        self._view_syms = set(syms) | ({book} if book else set())
        self.feed.subscribe(syms + ([book] if book and book not in syms else []))
        if self.depth and book:
            self.depth.watch([book])

    def _push_book(self) -> None:
        demo = getattr(self.client, "fake_book", None)
        sym = self.book_symbol()
        if demo and sym:                                  # pretend market: a made-up book and trades
            book, trade = demo(sym)
            self.books[sym] = book
            if trade:
                self.tape(sym).add(trade)
            self._book_dirty = True
        mono = _time.monotonic()
        with_tape = mono >= self._next_tape
        if self._book_dirty or with_tape:
            payload = self.book_payload(with_tape)
            if payload:
                self.broadcast(payload)
            self._book_dirty = False
            if with_tape:
                self._next_tape = mono + 2.0

    def tick_loop(self) -> None:
        last_chain = 0.0
        while True:
            _time.sleep(0.5)
            try:
                self._push_book()
            except Exception:
                pass
            try:
                self.ticks.flush()
                if self.client is None:
                    continue
                with self.lock:
                    idx = self.view.index
                    mono = _time.monotonic()
                    can_rest = not self.limited and Budget.left() > 50
                    if mono >= self._next_bars:
                        if can_rest and mono - self._last_rest >= BARS_REST_EVERY:
                            self._last_rest = mono
                            self.refresh_bars(idx)
                        elif can_rest:
                            self.refresh_bars(idx, options_only=True)    # only a new ATM strike costs a call
                        self._subscribe()
                        self.broadcast(self.bars(idx))
                        self._next_bars = mono + (60 - self.clock().second) + 3
                    if can_rest and mono - last_chain >= CHAIN_EVERY:
                        last_chain = mono
                        self.refresh_chain(idx)
                        if Budget.left() > 1500:
                            self.fill_week(idx)
                        self.broadcast(self.analytics(idx))
                try:
                    self.scan_step()
                except DailyLimit:
                    raise
                except Exception as exc:
                    if login_problem(exc):
                        raise
                    self.note(f"volume scanner: {str(exc)[:160]}")
                if not self.limited:
                    self.status = "live"
                self.broadcast({"type": "status", "status": self.status_text()}) if int(mono) % 15 == 0 else None
            except DailyLimit as exc:
                self.limited = True
                self.note(str(exc))
                self.broadcast({"type": "status", "status": self.status_text()})
                _time.sleep(5)
            except Exception as exc:
                if login_problem(exc):
                    with self.lock:
                        self.logout(str(exc))
                    continue
                self.status = f"problem: {str(exc)[:160]}"
                self.note(self.status)
                self.broadcast({"type": "status", "status": self.status})
                _time.sleep(3)

    def app(self):
        from starlette.applications import Starlette
        from starlette.concurrency import run_in_threadpool
        from starlette.responses import HTMLResponse, PlainTextResponse, Response
        from starlette.routing import Route, WebSocketRoute
        from starlette.websockets import WebSocket, WebSocketDisconnect

        allowed = {f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"}
        types = {"js": "application/javascript", "css": "text/css"}

        async def page(request):
            if request.query_params.get("k") != self.key:
                return PlainTextResponse("Start the desk with start_desk.bat (key missing).", status_code=403)
            return HTMLResponse((WEB / "index.html").read_text(encoding="utf-8").replace("__KEY__", self.key))

        async def asset(request):
            name = request.path_params["name"]
            if name == "lwc.js":
                return Response(LIB.read_bytes(), media_type=types["js"])
            p = WEB / name
            if name in ("app.js", "style.css") and p.exists():
                return Response(p.read_bytes(), media_type=types[name.rsplit(".", 1)[1]])
            return PlainTextResponse("not found", status_code=404)

        async def ws_endpoint(ws: WebSocket):
            origin = ws.headers.get("origin")
            if ws.query_params.get("k") != self.key or (origin and origin not in allowed):
                await ws.close(code=4403)
                return
            await ws.accept()
            self.loop = asyncio.get_running_loop()
            q: asyncio.Queue = asyncio.Queue(maxsize=5000)
            self.queues.add(q)

            async def sender():
                while True:
                    await ws.send_text(await q.get())

            task = asyncio.create_task(sender())
            try:
                while True:
                    msg = json.loads(await ws.receive_text())
                    try:
                        replies = await run_in_threadpool(self.handle, msg)
                    except Exception as exc:
                        replies = [{"type": "result", "op": msg.get("op"), "ok": False, "msg": f"error: {exc}"}]
                    for r in replies:
                        await ws.send_text(json.dumps(r, default=str))
            except (WebSocketDisconnect, RuntimeError):
                pass
            finally:
                task.cancel()
                self.queues.discard(q)

        return Starlette(routes=[Route("/", page), Route("/a/{name}", asset), WebSocketRoute("/ws", ws_endpoint)])

    def start(self, serve: bool = True) -> None:
        if self._threads:
            return
        self._threads = True
        self.try_saved_login()
        threading.Thread(target=self.tick_loop, name="desk-loop", daemon=True).start()
        if serve:
            import uvicorn
            server = uvicorn.Server(uvicorn.Config(self.app(), host="127.0.0.1", port=self.port, log_level="warning",
                                                   ws="auto"))
            threading.Thread(target=server.run, name="desk-server", daemon=True).start()


def _bar(c: Candle) -> dict:
    b, s = split_volume(c)
    return {"t": c.ts, "o": c.open, "h": c.high, "l": c.low, "c": c.close, "v": c.volume, "bv": b, "sv": s}


__all__ = ["DeskService", "View"]
