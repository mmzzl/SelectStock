"""止损挂高价限价单 + 14:57 兜底的防漂移测试（2026-12-02 口径）。

钉住五件事：
  1. 挂单价 = 触发现价 × (1+lift_pct)，按 0.01 取整、钳涨停，注入假规则跟着变；
  2. 止损首触只登记挂单、不写账本；现价回到挂单价才按更优现价成交；
  3. 到 14:57 仍未触及 ⇒ 按现价兜底全清，不跨日；
  4. 已成交/当天已有 sell ⇒ 挂单失效，绝不重复卖；
  5. 分批止盈不受影响，仍按现价成交（口径隔离）。
"""
from __future__ import annotations

import copy
import json
import sys
from datetime import datetime, time as dtime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import paper_exit_fill as ef              # noqa: E402
from scripts import paper_watcher as pw                # noqa: E402
from scripts.paper_book import active_rules            # noqa: E402

DAY = "2026-12-02"
H = {"code": "603358", "name": "华达科技", "qty": 1500, "orig_qty": 1500,
     "sold_qty": 0, "entry": 19.97, "cost_basis": 19.98,
     "buy_date": "2026-12-01", "signal_day": "2026-11-30"}
Q_STOP = {"price": 18.96, "high": 19.76, "low": 18.96, "prev_close": 19.17,
          "limit_up": 21.09, "limit_down": 17.25, "volume": 1000,
          "avg_price": 19.38, "quote_time": "2026120200000000"}


@pytest.fixture(scope="module")
def rules():
    return active_rules()


# ------------------------------------------------------------------ 纯函数
def test_stop_limit_price_formula(rules):
    q = {"limit_up": 21.09, "limit_down": 17.25}
    assert ef.stop_limit_price(18.96, rules, q) == pytest.approx(19.05)
    assert ef.stop_limit_price(19.17, rules, q) == pytest.approx(19.27)
    assert ef.stop_limit_price(21.00, rules, q) == pytest.approx(21.09)  # 钳涨停


def test_stop_limit_price_follows_injected_rules(rules):
    fake = copy.deepcopy(rules)
    fake["execution"]["intraday_fill"]["stop_limit"]["lift_pct"] = 0.02
    assert ef.stop_limit_price(18.96, fake, {}) == pytest.approx(19.34)
    fake["execution"]["intraday_fill"]["stop_limit"]["enabled"] = False
    assert ef.stop_limit_price(18.96, fake, {}) == pytest.approx(18.96)  # 关掉退回现价


def test_stop_limit_reached_and_fallback(rules):
    assert ef.stop_limit_reached(19.05, 19.05)
    assert ef.stop_limit_reached(19.20, 19.05)       # 更优价，按现价成交
    assert not ef.stop_limit_reached(18.80, 19.05)
    assert not ef.stop_limit_fallback(dtime(14, 56), rules)
    assert ef.stop_limit_fallback(dtime(14, 57), rules)
    assert ef.stop_limit_fallback(dtime(15, 0), rules)
    fake = copy.deepcopy(rules)
    fake["execution"]["intraday_fill"]["stop_limit"]["fallback_time"] = "14:50"
    assert ef.stop_limit_fallback(dtime(14, 50), fake)


# ------------------------------------------------------------------ watcher
def _setup(monkeypatch, tmp_path, rules, *, state=None):
    st = state or {"cash": 1009.23, "holding": dict(H)}
    q = dict(Q_STOP)
    book, sent = [], []
    monkeypatch.setattr(pw, "EXIT_PLAN_DIR", tmp_path)
    monkeypatch.setattr(pw, "fetch_quote", lambda code: q)
    monkeypatch.setattr(pw, "load_state", lambda: copy.deepcopy(st))
    def _save(s):
        st.clear()                      # 真实 write_json 是整体覆盖，不是 update
        st.update(copy.deepcopy(s))
    monkeypatch.setattr(pw, "save_state", _save)
    monkeypatch.setattr(pw, "append_book", lambda rows: book.extend(rows))
    monkeypatch.setattr(pw.planner, "recent_amplitude", lambda *a, **k: 7.6)
    monkeypatch.setattr(pw.planner, "session_elapsed", lambda *a, **k: 0.5)
    monkeypatch.setattr(pw.execution, "sell_watch_started", lambda *a, **k: True)
    monkeypatch.setattr(pw, "quote_is_fresh", lambda *a, **k: True)
    # 2026-12-16：本用例测旧『单点触价止盈/止损挂单』路径，隔离概率区间分时接口
    monkeypatch.setattr(pw.range_pricing, "fetch_minute_series", lambda *a, **k: [])
    monkeypatch.setattr(pw, "today", lambda: DAY)
    monkeypatch.setattr(pw.paper_notify, "emit",
                        lambda e, p, **kw: sent.append((e, p)) or True)
    return q, st, book, sent


def test_first_touch_places_order_without_selling(monkeypatch, tmp_path, rules):
    q, st, book, sent = _setup(monkeypatch, tmp_path, rules)
    res = pw.run_sell_round(dict(H), rules, {}, at=dtime(10, 39))
    assert res["stop_limit_placed"] is True
    assert res["order_price"] == pytest.approx(19.05)
    assert res["price"] == pytest.approx(18.96)
    assert book == [] and sent == []
    assert st["holding"]["qty"] == 1500
    assert st["stop_limit_order"]["code"] == "603358"
    assert st["stop_limit_order"]["day"] == DAY
    assert st["stop_limit_order"]["trigger_price"] == pytest.approx(18.96)


def test_pending_then_fills_at_better_price(monkeypatch, tmp_path, rules):
    q, st, book, sent = _setup(monkeypatch, tmp_path, rules)
    pw.run_sell_round(dict(H), rules, {}, at=dtime(10, 39))
    # 10:40 没回到挂单价：继续挂，不卖
    q["price"] = 18.80
    q["low"] = 18.80
    res = pw.run_sell_round(dict(H), rules, {}, at=dtime(10, 40))
    assert res["pending_stop_limit"] is True
    assert book == [] and st["holding"]["qty"] == 1500
    # 尾盘拉回 19.17 >= 挂单价 19.05：按更优现价成交
    q["price"] = 19.17
    q["low"] = 18.80
    rec = pw.run_sell_round(dict(H), rules, {}, at=dtime(14, 50))
    assert rec["reason"] == "止损" and rec["qty"] == 1500
    assert rec["price"] == pytest.approx(19.17)
    assert len(book) == 1 and st["holding"] is None
    assert "stop_limit_order" not in st
    assert [e for e, _ in sent] == ["exit_filled"]


def test_fallback_at_1457(monkeypatch, tmp_path, rules):
    q, st, book, sent = _setup(monkeypatch, tmp_path, rules)
    pw.run_sell_round(dict(H), rules, {}, at=dtime(10, 39))
    q["price"] = 18.82
    q["low"] = 18.82
    rec = pw.run_sell_round(dict(H), rules, {}, at=dtime(14, 57))
    assert rec["price"] == pytest.approx(18.82)
    assert "尾盘兜底" in rec["note"]
    assert len(book) == 1 and st["holding"] is None


def test_no_double_sell_after_fill(monkeypatch, tmp_path, rules):
    q, st, book, sent = _setup(monkeypatch, tmp_path, rules)
    pw.run_sell_round(dict(H), rules, {}, at=dtime(10, 39))
    q["price"] = 19.17
    pw.run_sell_round(dict(H), rules, {}, at=dtime(14, 50))
    # 持仓已清空，后续轮次不会再卖
    q["price"] = 19.30
    assert pw.run_sell_round(dict(H), rules, {}, at=dtime(14, 55)) is None
    assert len(book) == 1


def test_ladder_unaffected_by_stop_limit(monkeypatch, tmp_path, rules):
    """分批止盈仍按现价成交，不受止损挂单段影响。"""
    q, st, book, sent = _setup(monkeypatch, tmp_path, rules)
    q["price"] = 20.10
    q["low"] = 20.10
    q["high"] = 20.30
    (tmp_path / f"{DAY}.json").write_text(
        json.dumps({"date": DAY, "preview": {"ceiling": 20.1881}}), encoding="utf-8")
    rec = pw.run_sell_round(dict(H), rules, {}, at=dtime(10, 45))
    assert rec["reason"] == "止盈"
    assert rec["price"] == pytest.approx(20.10)
    assert "stop_limit_order" not in st
