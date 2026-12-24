"""单票串行硬闸防漂移测试（2026-11-25）。

真实事故：11-19 买入 001389 300 股（含费 ¥24,645.32）后，11-20 09:25 又买入
601133，`paper_watcher.buy()` 无条件覆盖 `state.holding`，001389 从持仓字段消失：
  - 它的止损再也没人盯（当日 low 77.20 < 止损线 78.0045）；
  - 买入款扣了，卖出回款从未入账，现金假性只剩 ¥8,039.54；
  - 权益曲线按「现金 + 当前持仓市值」看，11-20 像跌了 75%（其实是资产被覆盖）。

真源 `account.max_positions=1 / buy_only_when_flat=true` 本来就要求卖出后才能买新的；
本测试只钉住「持仓期间不许下第二只票」，不是新增口径。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import paper_book as pb                  # noqa: E402
from scripts import paper_watcher as pw               # noqa: E402


@pytest.fixture(scope="module")
def rules():
    return pb.active_rules()


def _order(code: str = "601133") -> dict:
    return {"code": code, "name": "", "signal_day": "2026-11-19",
            "watch_day": "2026-11-20", "prev_close": 17.33,
            "limit_price": 16.98, "price_base_close": 17.33,
            "buy_dip": -0.02, "watch_list": []}


def _st(holding: dict | None) -> dict:
    return {"cash": 1240.74, "start_equity": 25000.0, "holding": holding}


def test_buy_blocked_by_holding_pure_cases():
    h = {"code": "001389", "qty": 300, "entry": 82.11, "cost_basis": 82.1511}
    assert pw.buy_blocked_by_holding(_st(h), "601133") == "001389"
    assert pw.buy_blocked_by_holding(_st(h), "001389") is None
    assert pw.buy_blocked_by_holding(_st(None), "601133") is None
    assert pw.buy_blocked_by_holding({}, "601133") is None


def test_run_round_blocks_second_buy_without_even_fetching_quote(monkeypatch, rules):
    """持仓未清时不许取价、不许成交——这正是 11-20 事故要拦的动作。"""
    called = []

    def _fetch(code):
        called.append(code)
        raise AssertionError("持仓未清时根本不该进入取价/成交判定")

    monkeypatch.setattr(pw, "fetch_quote", _fetch)
    peak = {}
    out = pw.run_round(_order(), _st({"code": "001389", "qty": 300}),
                       peak, rules=rules)

    assert out == "holding_blocked"
    assert called == []
    assert "001389" in peak["note"]


def test_run_round_proceeds_when_flat(monkeypatch, rules):
    """空仓时照常走原判定，不能被新闸误挡。"""
    monkeypatch.setattr(pw, "fetch_quote", lambda code: None)
    peak = {}
    out = pw.run_round(_order(), _st(None), peak, rules=rules)
    assert out == "notradable"


def test_run_round_proceeds_for_same_code(monkeypatch, rules):
    """同一只票不止是加仓场景，也不该被闸挡住，交给原判定。"""
    monkeypatch.setattr(pw, "fetch_quote", lambda code: None)
    peak = {}
    out = pw.run_round(_order("001389"),
                       _st({"code": "001389", "qty": 300}), peak, rules=rules)
    assert out == "notradable"
