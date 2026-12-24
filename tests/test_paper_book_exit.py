"""影子账号出场口径（用户 2026-11-09 22:55 拍板）：止损 -5% / 浮盈即卖 / 最多 10 交易日。

纯函数测试：不连 qlib、不读真实账本，构造日线 + 盯盘 quote 直接验 plan_exit。
用户原话：「只要比成本高就卖，具体卖多少根据实际盯盘来进行决定，只要价格达到就算成交」。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import paper_book as pb                                  # noqa: E402

ENTRY = 19.62          # 002811 真实买入价
CB = 19.6298           # 含买入佣金的真实成本
FLOOR = pb.breakeven_price(CB)
STOP_LINE = ENTRY * 0.95


def _bars(rows):
    """rows: [(date, high, low, close)]；第一根是买入日，plan_exit 会跳过它。"""
    return pd.DataFrame([
        {"date": d, "code": "002811", "open": lo, "high": hi, "low": lo, "close": cl}
        for d, hi, lo, cl in rows
    ])


def _one_hold_day(high=22.59, low=20.96, close=22.59):
    """买入 11-06，持有第一根 11-09（当天涨停，与实盘一致）。"""
    return _bars([("2026-11-06", 21.29, 19.62, 20.54),
                  ("2026-11-09", high, low, close)])


# ------------------------------------------------------------------ 成本/保本
def test_breakeven_covers_sell_fees_and_zero_net_return():
    """「比成本高就卖」= 卖出后真的不亏：保本价要覆盖卖出佣金 + 印花税。"""
    assert FLOOR > CB
    assert abs(pb.net_return_pct(FLOOR, CB)) < 0.001
    assert abs(1000 * FLOOR * (1 - pb.SELL_FEE) - 1000 * CB) < 0.01
    assert pb.SELL_FEE == pytest.approx(0.001)


# ------------------------------------------------------------------ 止损 -5%
def test_stop_triggers_at_minus_5_percent():
    df = _bars([("2026-11-06", 20.0, 19.62, 20.0),
                ("2026-11-09", 19.0, STOP_LINE - 0.01, 18.7)])
    ex, reason, px = pb.plan_exit(df, ENTRY, -0.05, 10, cost_basis=CB, quotes={})
    assert reason == "止损"
    assert str(ex["date"]) == "2026-11-09"
    assert px == pytest.approx(STOP_LINE)      # min(收盘 18.70, 止损线 18.639)


def test_minus_4_percent_does_not_stop_and_no_take_profit_below_floor():
    df = _bars([("2026-11-06", 20.0, 19.62, 20.0),
                ("2026-11-09", 19.2, ENTRY * 0.96, 19.0)])
    ex, reason, px = pb.plan_exit(df, ENTRY, -0.05, 10, cost_basis=CB, quotes={})
    assert (ex, reason, px) == (None, None, None)


# ------------------------------------------------------------------ 浮盈即卖
def test_take_profit_on_limit_up_price_reached_is_filled():
    """涨停封板也照成交：不做排队/封板/成交量否决（用户「价格达到就算成交」）。"""
    df = _one_hold_day()
    ex, reason, px = pb.plan_exit(
        df, ENTRY, -0.05, 10, cost_basis=CB,
        quotes={"2026-11-09": {"last": 22.59, "note": "涨停封板 22.59"}})
    assert str(ex["date"]) == "2026-11-09"
    assert reason == "止盈"
    assert px == pytest.approx(22.59)
    assert pb.net_return_pct(px, CB) > 14.0


def test_take_profit_falls_back_to_close_without_intraday_data():
    df = _one_hold_day()
    _, reason, px = pb.plan_exit(df, ENTRY, -0.05, 10, cost_basis=CB, quotes={})
    assert reason == "止盈" and px == pytest.approx(22.59)


def test_high_below_floor_never_triggers_take_profit():
    """盘中最高价没摸到保本价就不卖，转由止损/到期接管。"""
    df = _one_hold_day(high=19.60, low=19.30, close=19.50)
    ex, reason, px = pb.plan_exit(df, ENTRY, -0.05, 10, cost_basis=CB, quotes={})
    assert (ex, reason, px) == (None, None, None)


def test_sell_price_override_is_capped_by_days_high():
    """指定价不能虚构一个当天没出现过的价格。"""
    df = _one_hold_day()
    _, reason, px = pb.plan_exit(df, ENTRY, -0.05, 10,
                                 cost_basis=CB, quotes={}, sell_price=30.0)
    assert reason == "止盈" and px == pytest.approx(22.59)


def test_sell_price_below_floor_is_clamped_to_breakeven():
    """盯盘价/指定价低于保本价也不能亏着卖。"""
    df = _one_hold_day()
    _, reason, px = pb.plan_exit(df, ENTRY, -0.05, 10,
                                 cost_basis=CB, quotes={}, sell_price=19.0)
    assert reason == "止盈" and px == pytest.approx(FLOOR)


def test_take_profit_never_realizes_a_loss():
    for close in (19.70, 20.00, 21.00, 22.59):
        df = _one_hold_day(high=22.59, low=20.96, close=close)
        _, reason, px = pb.plan_exit(df, ENTRY, -0.05, 10, cost_basis=CB, quotes={})
        assert reason == "止盈"
        assert px >= CB
        assert pb.net_return_pct(px, CB) > 0


# ------------------------------------------------------------------ 盯盘价来源
def test_sell_price_field_has_priority_over_last():
    quotes = {"2026-11-09": {"sell_price": 21.0, "last": 22.59}}
    assert pb.watched_sell_price("2026-11-09", "002811", 20.0, quotes) == 21.0


def test_intraday_quote_ignores_quote_for_another_stock(tmp_path, monkeypatch):
    d = tmp_path / "intraday"
    d.mkdir()
    (d / "2026-11-09.json").write_text(
        json.dumps({"order": {"code": "603366"}, "last": 8.81}), encoding="utf-8")
    monkeypatch.setattr(pb, "BOOK_DIR", tmp_path)
    assert pb.intraday_quote("2026-11-09", "002811") == {}
    assert pb.intraday_quote("2026-11-09", "603366")["last"] == 8.81
    assert pb.intraday_quote("2026-11-08", "002811") == {}


# ------------------------------------------------------------------ 优先级 / 到期
def test_stop_wins_over_take_profit_on_same_bar():
    """日线还原不出盘中先后，保守按「先亏后赚」，止损优先。"""
    df = _one_hold_day(high=22.59, low=18.60, close=22.59)
    _, reason, px = pb.plan_exit(df, ENTRY, -0.05, 10,
                                 cost_basis=CB, quotes={}, sell_price=22.59)
    assert reason == "止损" and px == pytest.approx(STOP_LINE)


def test_expiry_on_tenth_holding_day_when_no_stop_no_profit():
    rows = [("buy", 19.8, 19.62, 19.7)]
    rows += [(f"d{i}", 19.5, 19.3, 19.4) for i in range(1, 11)]
    df = _bars(rows)
    ex, reason, px = pb.plan_exit(df, ENTRY, -0.05, 10, cost_basis=CB, quotes={})
    assert str(ex["date"]) == "d10"
    assert reason == "到期" and px == pytest.approx(19.4)


def test_no_take_profit_switch_restores_old_two_rule_behavior():
    """--no-take-profit 只留止损/到期，便于旧口径对照。"""
    df = _one_hold_day()
    ex, reason, px = pb.plan_exit(df, ENTRY, -0.05, 10,
                                  cost_basis=CB, take_profit=False, quotes={})
    assert (ex, reason, px) == (None, None, None)


# ------------------------------------------------------------------ 调度口径
def test_scheduler_pins_new_exit_parameters():
    conf = (ROOT / "config" / "inputs.conf").read_text(encoding="utf-8")
    line = next(x for x in conf.splitlines()
                if x.startswith("[script://") and "paper_book.py" in x)
    assert "--settle" in line
    assert "--stop -0.05" in line
    assert "--hold 10" in line
