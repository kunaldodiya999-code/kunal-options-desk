"""Order book (open orders, FYERS 50 / 5 levels) and traded volume (executed orders) - owner 4 Dec 2026."""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from desk.candles import IST
from desk.demo import DemoClock, DemoFyers, demo_master
from desk.depth import Tape, book_from_depth5, book_from_tbt, rebuild_tape
from desk.service import DeskService

T = datetime(2026, 12, 4, 11, 0, tzinfo=IST)


def test_fifty_level_book_keeps_every_level_with_orders():
    bp = [25900 - 0.1 * i for i in range(50)]
    ap = [25900.1 + 0.1 * i for i in range(50)]
    d = SimpleNamespace(bidprice=bp, askprice=ap, bidqty=[65 * (i + 1) for i in range(50)],
                        askqty=[130] * 49 + [0], bidordn=[3] * 50, askordn=[2] * 50, tbq=500000, tsq=420000)
    b = book_from_tbt("NSE:NIFTY26DECFUT", d)
    assert len(b["bids"]) == 50 and len(b["asks"]) == 49                     # an empty level is left out
    assert b["bids"][0] == (25900.0, 65.0, 3) and b["asks"][0][0] == pytest.approx(25900.1)
    assert b["tbq"] == 500000 and "50-level" in b["source"]


def test_five_level_fallback_message():
    msg = {"symbol": "BSE:SENSEX26DECFUT", **{f"bid_price{i}": 84000 - i for i in range(1, 6)},
           **{f"bid_size{i}": 20 * i for i in range(1, 6)}, **{f"bid_order{i}": i for i in range(1, 6)},
           **{f"ask_price{i}": 84000 + i for i in range(1, 6)}, **{f"ask_size{i}": 40 for i in range(1, 6)},
           **{f"ask_order{i}": 2 for i in range(1, 6)}, "tot_buy_qty": 9000, "tot_sell_qty": 7000}
    b = book_from_depth5("BSE:SENSEX26DECFUT", msg)
    assert [x[0] for x in b["bids"]] == [83999, 83998, 83997, 83996, 83995]
    assert len(b["asks"]) == 5 and b["tsq"] == 7000 and "5-level" in b["source"]


def test_tape_sides_and_ladder():
    t = Tape()
    t.add({"ltp": 100.0, "vol": 1000, "bid": 99.9, "ask": 100.0}, T)
    assert t.add({"ltp": 100.0, "vol": 1300, "bid": 99.9, "ask": 100.1}, T) == (100.0, 300.0, "buy")   # at the ask
    assert t.add({"ltp": 99.9, "vol": 1500, "bid": 99.8, "ask": 100.0}, T) == (99.9, 200.0, "sell")    # at the bid
    assert t.add({"ltp": 99.9, "vol": 1500, "bid": 99.8, "ask": 100.0}, T) is None                     # no new trade
    assert t.add({"ltp": 99.95, "vol": 1600}, T)[2] == "buy"                  # between bid and ask: higher -> buy
    lad = t.ladder(rows=10)
    assert lad["buy"] == 400 and lad["sell"] == 200 and lad["delta"] == 200
    assert sum(r["buy"] for r in lad["rows"]) == 400 and any(r["poc"] for r in lad["rows"])
    assert lad["rows"][0]["price"] >= lad["rows"][-1]["price"]               # highest price first


def test_tape_rebuilt_from_saved_ticks(tmp_path):
    f = tmp_path / "t.jsonl"
    rows = [{"rx": T.timestamp() + i, "ltp": 100 + (i % 2) * 0.1, "vol": 1000 + 100 * i, "bid": 100, "ask": 100.1}
            for i in range(6)]
    f.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    assert rebuild_tape(f).ladder()["buy"] + rebuild_tape(f).ladder()["sell"] == 500


def test_demo_desk_sends_the_book_and_the_traded_ladder(tmp_path):
    clock = DemoClock(speed=0)
    svc = DeskService(folder=tmp_path, client=DemoFyers(clock), master_loader=demo_master(clock), start_feed=False,
                      clock=clock, port=8891)
    out = svc.handle({"op": "view", "index": "NIFTY", "book": "FUT"})
    sent = []
    svc.broadcast = sent.append
    for _ in range(3):
        svc._next_tape = 0
        svc._push_book()
    book = [m for m in sent if m["type"] == "book"][-1]
    assert book["symbol"].endswith("FUT") and len(book["book"]["bids"]) == 50 and len(book["book"]["asks"]) == 50
    assert book["tape"] and book["tape"]["buy"] + book["tape"]["sell"] > 0
    assert any(o["type"] == "book" for o in out)
    svc.handle({"op": "view", "book": "CE"})
    assert svc.book_symbol().endswith("CE")


def test_big_trades_on_futures_use_the_owners_quantity(tmp_path):
    clock = DemoClock(speed=0)
    svc = DeskService(folder=tmp_path, client=DemoFyers(clock), master_loader=demo_master(clock), start_feed=False,
                      clock=clock, port=8890)
    assert not svc.big_enough({"symbol": "NSE:NIFTY26DECFUT", "qty": 325})          # 5 lots: hidden
    assert svc.big_enough({"symbol": "NSE:NIFTY26DECFUT", "qty": 650})              # 10 lots: shown
    assert not svc.big_enough({"symbol": "BSE:SENSEX26DECFUT", "qty": 580})
    assert svc.big_enough({"symbol": "BSE:SENSEX26DECFUT", "qty": 600})
    assert not svc.big_enough({"symbol": "NSE:BANKNIFTY26DECFUT", "qty": 270})      # BANKNIFTY is not NIFTY
    assert svc.big_enough({"symbol": "NSE:NIFTY26D0125800CE", "qty": 65})           # options keep the Rs 50 lakh rule
    svc.save_settings({"big_fut_qty": {"NIFTY": 1300}})
    again = DeskService(folder=tmp_path, client=DemoFyers(clock), master_loader=demo_master(clock), start_feed=False,
                        clock=clock, port=8889)
    assert not again.big_enough({"symbol": "NSE:NIFTY26DECFUT", "qty": 650})        # setting kept on the PC


def test_dropdown_gets_the_contract_months(tmp_path):
    clock = DemoClock(speed=0)
    svc = DeskService(folder=tmp_path, client=DemoFyers(clock), master_loader=demo_master(clock), start_feed=False,
                      clock=clock, port=8888)
    out = svc.handle({"op": "view", "index": "NIFTY"})
    fu = next(o for o in out if o["type"] == "bars")["futures"]
    assert fu["near"]["month"] == "NOV" and fu["next"]["month"] == "DEC" and fu["near"]["days_left"] >= 0
