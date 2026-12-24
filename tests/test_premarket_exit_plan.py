"""盘前出场计划的防漂移测试（2026-11-12 05:45 口径）。

钉住三件事：
  1. 静态价位（止损线 / 保本价 / 涨跌停 / 四档阶梯 / 到期日）算得对；
  2. 注入假规则，价位跟着变 —— 证明没藏第二份口径；
  3. 只算不落账：--dry-run 不写不推；正常跑只写 preview 字段、不覆盖盘中 exit_plan。
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import premarket_exit_plan as pep           # noqa: E402
from scripts.paper_book import active_rules             # noqa: E402

DAY = "2026-11-12"
HOLDING = {"code": "601188", "name": "龙江交通", "qty": 6600, "orig_qty": 6600,
           "sold_qty": 0, "entry": 4.31, "cost_basis": 4.3122,
           "buy_date": "2026-11-11", "signal_day": "2026-11-10"}


@pytest.fixture(scope="module")
def rules():
    return active_rules()


def _patch_common(monkeypatch, tmp_path):
    monkeypatch.setattr(pep, "EXIT_PLAN_DIR", tmp_path)
    monkeypatch.setattr(pep, "load_state", lambda: {"cash": 64.897, "holding": dict(HOLDING)})
    monkeypatch.setattr(pep.execution, "sell_watch_started", lambda *a, **kw: True)
    monkeypatch.setattr(pep.pb, "bars", lambda *a, **kw: pd.DataFrame(
        {"date": ["2026-11-10", "2026-11-11"], "close": [4.61, 4.29]}))
    monkeypatch.setattr(pep.planner, "recent_amplitude", lambda *a, **kw: 8.0)


def test_build_preview_static_prices(rules):
    p = pep.build_preview(HOLDING, rules, DAY, prev_close=4.29, amp_pct=8.0)
    assert p["limit_up"] == 4.72 and p["limit_down"] == 3.86
    assert p["stop_price"] == pytest.approx(4.31 * 0.95, abs=1e-4)
    assert p["breakeven"] == pytest.approx(4.3122 / (1 - 0.001), abs=1e-4)
    assert p["stop_price"] < p["prev_close"] < p["breakeven"] < p["ceiling"] <= p["limit_up"]
    assert len(p["ladder"]) == 4
    assert [x["cum_qty"] for x in p["ladder"]] == [1600, 3300, 4900, 6600]
    assert all(p["ladder"][i]["price"] < p["ladder"][i + 1]["price"] for i in range(3))
    assert p["held_days"] == 1 and p["max_hold_days"] == 10
    assert p["expiry_day"] == "2026-11-25"
    assert "静态" in p["note"]


def test_preview_follows_injected_rules(rules):
    base = pep.build_preview(HOLDING, rules, DAY, prev_close=4.29, amp_pct=8.0)

    fake = copy.deepcopy(rules)
    fake["exit"]["stop_pct"] = -0.08
    p1 = pep.build_preview(HOLDING, fake, DAY, prev_close=4.29, amp_pct=8.0)
    assert p1["stop_price"] == pytest.approx(4.31 * 0.92, abs=1e-4)
    assert p1["stop_price"] != base["stop_price"]

    fake2 = copy.deepcopy(rules)
    fake2["exit"]["sizing"]["strength"]["below_avg_mult"] = 0.4
    p2 = pep.build_preview(HOLDING, fake2, DAY, prev_close=4.29, amp_pct=8.0)
    assert p2["ceiling"] < base["ceiling"]

    fake3 = copy.deepcopy(rules)
    fake3["exit"]["sizing"]["ladder"] = [
        {"max_progress": 1.01, "cum_ratio": 1.0, "label": "只留一档"}]
    p3 = pep.build_preview(HOLDING, fake3, DAY, prev_close=4.29, amp_pct=8.0)
    assert len(p3["ladder"]) == 1 and p3["ladder"][0]["cum_qty"] == 6600

    fake4 = copy.deepcopy(rules)
    fake4["exit"]["max_hold_trading_days"] = 5
    p4 = pep.build_preview(HOLDING, fake4, DAY, prev_close=4.29, amp_pct=8.0)
    assert p4["expiry_day"] != base["expiry_day"]


def test_dry_run_writes_nothing(tmp_path, monkeypatch, rules):
    sent = []
    _patch_common(monkeypatch, tmp_path)
    monkeypatch.setattr(pep.paper_notify, "emit",
                        lambda *a, **kw: sent.append(a) or True)
    p = pep.run(DAY, dry_run=True)
    assert p is not None and p["code"] == "601188"
    assert list(tmp_path.iterdir()) == []
    assert sent == []


def test_run_writes_preview_and_keeps_exit_plan(tmp_path, monkeypatch):
    sent = []
    _patch_common(monkeypatch, tmp_path)
    path = tmp_path / f"{DAY}.json"
    path.write_text(json.dumps({"date": DAY, "code": "601188",
                                "exit_plan": {"target_cum_ratio": 0.5},
                                "preview": {"old": True}}), encoding="utf-8")
    monkeypatch.setattr(pep.paper_notify, "emit",
                        lambda *a, **kw: sent.append(kw.get("dedupe_key")) or True)
    pep.run(DAY, dry_run=False)
    cur = json.loads(path.read_text(encoding="utf-8"))
    assert cur["exit_plan"] == {"target_cum_ratio": 0.5}     # 不覆盖盘中决策
    assert cur["preview"].get("old") is not True              # preview 被新计划替换
    assert "ladder" in cur["preview"] and "stop_price" in cur["preview"]
    assert sent == [f"{DAY}:601188"]


def test_no_holding_returns_none(monkeypatch, tmp_path):
    _patch_common(monkeypatch, tmp_path)
    monkeypatch.setattr(pep, "load_state", lambda: {"cash": 100, "holding": None})
    assert pep.run(DAY) is None
    assert list(tmp_path.iterdir()) == []
