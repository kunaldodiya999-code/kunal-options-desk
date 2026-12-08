"""Volume spike scanner (owner 8 Dec 2026): ladder, the filled-box rules, live candles, saved list, desk wiring."""

from datetime import datetime, timedelta

from desk.candles import IST, Candle
from desk.volscan import DEFAULTS, WAIT, VolumeScanner, check, clean_settings, ladder

DAY = datetime(2026, 12, 8, 9, 15, tzinfo=IST)


def mins(vols, start=DAY, price=100.0):
    return [Candle(int((start + timedelta(minutes=i)).timestamp()), price, price + 1, price - 1, price + 0.5, v)
            for i, v in enumerate(vols)]


def S(**kw):
    s = dict(DEFAULTS)
    s.update(kw)
    return s


def test_ladder_calls_itm_below_puts_itm_above():
    ks = [25600 + 50 * i for i in range(20)]                 # 25600 ... 26550
    rows = ladder(ks, 26010, itm=7, otm=5)
    calls = {k: p for k, side, p in rows if side == "CE"}
    puts = {k: p for k, side, p in rows if side == "PE"}
    assert calls[26000] == "ATM" and puts[26000] == "ATM"
    assert calls[25650] == "ITM 7" and calls[26250] == "OTM 5" and len(calls) == 13
    assert puts[26350] == "ITM 7" and puts[25750] == "OTM 5" and len(puts) == 13
    assert 25600 not in calls and 26300 not in calls


def test_empty_boxes_are_skipped_and_both_volume_boxes_must_pass():
    c = mins([100] * 20 + [600])
    assert check(c, S(ma_mult=5, prev_mult=None)) == {"x_ma": 6.0, "x_prev": None}
    assert check(c, S(ma_mult=None, prev_mult=3, prev_n=5)) == {"x_ma": None, "x_prev": 6.0}
    assert check(c, S(ma_mult=7, prev_mult=3)) is None                 # one filled box fails -> no spike
    assert check(c, S(ma_mult=None, prev_mult=None)) is None           # no volume box at all -> nothing
    assert check(mins([100] * 10 + [600]), S(ma_mult=5, ma_len=20)) == WAIT      # not enough candles yet
    assert check(mins([0] * 20 + [600]), S(ma_mult=5, prev_mult=None)) is None   # nothing to compare with


def test_price_lots_and_opening_boxes():
    c = mins([100] * 20 + [600])                               # close 100.5, 600 qty
    assert check(c, S(price_min=50, price_max=300)) is not None
    assert check(c, S(price_min=150)) is None and check(c, S(price_max=80)) is None
    assert check(c, S(min_lots=10), lot=75) is None and check(c, S(min_lots=8), lot=75) is not None
    assert check(c, S(skip_min=30)) is None and check(c, S(skip_min=15)) is not None    # spike at 09:35


def test_settings_from_the_page_blank_means_off():
    s = clean_settings({"ma_mult": "", "prev_mult": "4", "prev_n": "8", "price_min": " ", "tfs": ["1", "3", "7"],
                        "indexes": ["NIFTY"], "beep": False})
    assert s["ma_mult"] is None and s["prev_mult"] == 4 and s["prev_n"] == 8 and s["price_min"] is None
    assert s["tfs"] == [1, 3] and s["indexes"] == ["NIFTY"] and s["beep"] is False


def test_scanner_finds_spikes_on_each_candle_size_saves_and_rebuilds(tmp_path):
    clock = lambda: DAY + timedelta(minutes=61, seconds=3)
    sc = VolumeScanner(tmp_path, clock=clock)
    sc.save_settings({"ma_mult": 4, "ma_len": 20, "prev_mult": "", "tfs": [1, 5]})
    calls = {26000: "NSE:NIFTY25D0926000CE", 26050: "NSE:NIFTY25D0926050CE"}
    puts = {26000: "NSE:NIFTY25D0926000PE", 26050: "NSE:NIFTY25D0926050PE"}
    syms = sc.set_ladder("NIFTY", calls, puts, 26010, lot=65)
    assert set(syms) == set(calls.values()) | set(puts.values())
    yesterday = DAY - timedelta(days=1)
    vols = [100] * 61
    vols[40] = 2500                                            # 09:55 one huge minute
    for s in syms:
        sc.load(s, mins([100] * 375, start=yesterday) + mins(vols if s.endswith("26000CE") else [100] * 61))
    new = sc.scan(clock())
    got = {(x["symbol"][-7:], x["tf"], x["time"]) for x in new}
    assert got == {("26000CE", 1, "09:55"), ("26000CE", 5, "09:55")}          # the 5-min 09:55 candle holds it
    one = next(x for x in new if x["tf"] == 1)
    assert one["place"] == "ATM" and one["x_ma"] == 25.0 and one["lots"] == round(2500 / 65, 1) and one["count"] == 1
    assert sc.scan(clock()) == []                                            # each candle once
    again = VolumeScanner(tmp_path, clock=clock)                             # restart: today's list comes back
    assert [x["id"] for x in again.spikes] == [x["id"] for x in sc.spikes]
    sc.save_settings({"ma_mult": 30})                                        # stricter box -> list rebuilt
    assert sc.spikes == [] and sc.scan(clock()) == []


def test_live_ticks_build_one_minute_candles(tmp_path):
    sc = VolumeScanner(tmp_path)
    sc.set_ladder("NIFTY", {26000: "C"}, {26000: "P"}, 26000, lot=65)
    t = DAY + timedelta(minutes=30, seconds=5)
    sc.on_tick("C", {"ltp": 100, "vol": 1000}, t)
    sc.on_tick("C", {"ltp": 102, "vol": 1300}, t + timedelta(seconds=20))
    sc.on_tick("C", {"ltp": 99, "vol": 1350}, t + timedelta(seconds=40))
    sc.on_tick("C", {"ltp": 101, "vol": 1500}, t + timedelta(seconds=60))
    sc.on_tick("X", {"ltp": 5, "vol": 10}, t)                                 # not watched: ignored
    a, b = sc.minutes["C"]
    assert (a.open, a.high, a.low, a.close, a.volume) == (100, 102, 99, 99, 350) and b.volume == 150
    assert "X" not in sc.minutes


def test_desk_runs_the_scanner_on_the_pretend_market(tmp_path):
    from desk.demo import DemoClock, DemoFyers, demo_master
    from desk.service import DeskService
    clock = DemoClock(speed=0)
    clock.start = clock.start.replace(hour=13, minute=0, second=5)
    svc = DeskService(folder=tmp_path, client=DemoFyers(clock), master_loader=demo_master(clock), start_feed=False,
                      clock=clock, port=8898)
    svc.handle({"op": "volscan", "settings": {"indexes": ["NIFTY"], "ma_mult": "3", "prev_mult": "", "tfs": [1, 3]}})
    sent = []
    svc.broadcast = sent.append
    for _ in range(12):
        svc.scan_step()
    p = [m for m in sent if m["type"] == "volscan"][-1]
    assert p["watching"] == 26 and p["ready"] == 26
    assert p["spikes"] and all(x["index"] == "NIFTY" and x["x_ma"] >= 3 for x in p["spikes"])
    out = svc.handle({"op": "view", "index": "NIFTY", "tf": 5})
    assert any(m["type"] == "volscan" for m in out)
