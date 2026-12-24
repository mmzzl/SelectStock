"""明日委托单「挂单价基准」的防覆盖测试。

用户 2026-11-10 21:20：「601188 挂单价 4.11 = 昨收 4.19×(1-2%) 是不是错了呀，
是不是应该用今天的价格 4.61 进行计算呀」—— 是对的。委托单给**信号日的下一个交易日**
使用，那一天的昨收 = 信号日收盘价；信号日前收（4.19）只用于算涨幅。

这里钉住：
  1. 601188 / 605577 两个真实案例的正确挂单价；
  2. 用信号日前收定价会被两道硬闸拦下（比例闸 + 跌停闸）；
  3. 参数全部来自 config/paper_book_rules.json（注入假规则会跟着变，不是硬编码）；
  4. target.json.prev_close 语义、watcher.plan_order() 的一致性校验；
  5. 旧注释 / 旧口径已被标注作废，落盘委托单与 target 自洽。
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import paper_order_pricing as op                        # noqa: E402
from scripts import paper_watcher as watcher                        # noqa: E402
from scripts import paper_book as pb                                # noqa: E402

CASH = 28525.12


@pytest.fixture(scope="module")
def rules():
    return pb.active_rules()


# ------------------------------------------------------------------ 真实案例
def test_601188_uses_signal_day_close_not_prev_close(rules):
    """11-10 涨停收 4.61；挂单价必须 4.52，不是 4.11。"""
    p = op.compute_pricing(4.61, 4.19, CASH, rules)
    assert p["price_base"] == "signal_day_close"
    assert p["price_base_close"] == 4.61
    assert p["watch_prev_close"] == 4.61
    assert p["prev_close"] == 4.19          # 只用于涨幅，不参与定价
    assert p["limit_price"] == 4.52
    assert p["est_price"] == 4.61
    assert p["limit_down_ref"] == 4.15
    assert p["limit_price"] > p["limit_down_ref"]
    assert p["cash_needed"] <= p["cash_available"] and p["cash_left"] >= 0
    assert p["qty"] % 100 == 0 and p["qty"] == 6300


def test_601188_old_4_11_would_never_fill(rules):
    """旧挂单价 4.11 比次日跌停价 4.15 还低，物理上不可能成交。"""
    assert 4.11 < round(4.61 * 0.90, 2)
    assert (4.11 / 4.61 - 1) * 100 < -10
    with pytest.raises(ValueError, match="基准错位"):
        op.validate_limit_price(4.11, 4.61, rules["entry"]["buy_dip"], prev_close=4.19)


def test_605577_missed_fill_is_explained(rules):
    """11-04 收 15.73 → 11-05 应挂 15.42；当日最低 15.00 本可成交。"""
    p = op.compute_pricing(15.73, 14.30, 25000.0, rules)
    assert p["limit_price"] == 15.42
    assert 15.00 <= p["limit_price"]          # 旧挂 14.01 则接不到
    assert 14.01 < 15.00


# ------------------------------------------------------------------ 硬闸
def test_limit_down_gate_rejects_unfillable_price():
    """比例自洽但价格低于跌停价，也必须拒绝（防基准/参数同时写错）。"""
    with pytest.raises(ValueError, match="跌停"):
        op.validate_limit_price(4.14, 4.61, -0.102, limit_down_pct=0.10)


def test_gate_accepts_normal_price():
    d = op.validate_limit_price(4.52, 4.61, -0.02, limit_down_pct=0.10)
    assert d["price_base_close"] == 4.61 and d["ratio_to_base"] == pytest.approx(0.98, abs=0.001)


def test_nonpositive_close_rejected():
    with pytest.raises(ValueError, match="必须为正"):
        op.validate_limit_price(4.52, 0.0, -0.02)


# ------------------------------------------------------------------ 单一真源
def test_rules_pin_buy_price_base(rules):
    e = rules["entry"]
    assert e["price_base"] == "signal_day_close"
    assert e["buy_dip"] == -0.02
    assert e["limit_down_pct"] == 0.10
    assert e["watch_prev_close"]
    assert rules["cost"]["transfer_fee_pct"] == 0.00001
    assert rules["version"] == "2026-11-12"
    assert "4.61" in rules["clarification_2026_11_10_21_20"]["correct_meaning"]


def test_price_base_cannot_be_changed_back(rules):
    """把真源改回「信号日前收」必须报错，不能静默出单。"""
    fake = copy.deepcopy(rules)
    fake["entry"]["price_base"] = "prev_day_close"
    with pytest.raises(ValueError, match="signal_day_close"):
        op.compute_pricing(4.61, 4.19, CASH, fake)


def test_dip_is_not_hardcoded(rules):
    """注入假 buy_dip，挂单价必须跟着变 —— 证明代码没藏第二份口径。"""
    fake = copy.deepcopy(rules)
    fake["entry"]["buy_dip"] = -0.03
    p = op.compute_pricing(4.61, 4.19, CASH, fake)
    assert p["limit_price"] == 4.47
    assert p["buy_dip"] == -0.03


def test_invalid_dip_rejected(rules):
    fake = copy.deepcopy(rules)
    fake["entry"]["buy_dip"] = 0.05
    with pytest.raises(ValueError, match="buy_dip"):
        op.compute_pricing(4.61, 4.19, CASH, fake)


def test_missing_rules_fails_loud(tmp_path, monkeypatch, rules):
    monkeypatch.setattr(pb, "RULES_PATH", tmp_path / "gone.json")
    with pytest.raises(FileNotFoundError):
        op.compute_pricing(4.61, 4.19, CASH)


# ------------------------------------------------------------------ 作废声明
def test_legacy_price_sources_are_called_out(rules):
    blob = "\n".join(rules["do_not_regress_from"])
    assert "4.11" in blob and "14.01" in blob
    assert "1.095" in blob
    assert "nextday_order.py" in blob
    assert any("定价" in s["version"] and "SUPERSEDED" in s["status"]
               for s in rules["supersedes"])
    assert any("2026-11-10" in c["date"] for c in rules["changelog"])


def test_inputs_conf_no_longer_teaches_old_formula(rules):
    conf = (ROOT / "config" / "inputs.conf").read_text(encoding="utf-8")
    assert "挂单价=前收×1.095" not in conf
    assert "信号日收盘价" in conf
    assert "config/paper_book_rules.json" in conf
    assert "[script://scripts/nextday_order.py --json data/paper_book/nextday_order.json]" in conf


def test_nextday_order_calls_pricing_module():
    src = (ROOT / "scripts" / "nextday_order.py").read_text(encoding="utf-8")
    assert "compute_pricing(close, prev_close, cash" in src
    assert "paper_order_pricing" in src
    assert "os.environ" not in src            # buy_dip 不再走环境变量硬编码
    assert "prev_close * (1 + buy_dip)" not in src
    assert "order[\"watch_prev_close\"]" in src


def test_sync_checklist_covers_pricing(rules):
    blob = "\n".join(rules["sync_checklist"])
    for path in ("scripts/paper_order_pricing.py", "scripts/nextday_order.py",
                 "tests/test_paper_order_pricing.py"):
        assert path in blob, path


# ------------------------------------------------------------------ watcher 语义
def _write_target(monkeypatch, tmp_path, data):
    p = tmp_path / "target.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(watcher, "TARGET", p)
    monkeypatch.setattr(watcher, "today", lambda: "2026-11-11")
    return p


def test_watcher_uses_price_base_close(tmp_path, monkeypatch):
    _write_target(monkeypatch, tmp_path, {
        "code": "601188", "signal_day": "2026-11-10", "watch_day": None,
        "prev_close": 4.61, "price_base_close": 4.61, "buy_dip": -0.02,
        "limit_price": 4.52, "qty_hint": 6300, "done": False, "skipped": False})
    o = watcher.plan_order()
    assert o is not None
    assert o["limit_price"] == 4.52
    assert o["prev_close"] == 4.61
    assert o["price_base_close"] == 4.61
    # 涨停价估算基准也随之修正（旧值 4.19×1.098=4.60 会把正常价误判封板）
    assert round(o["prev_close"] * watcher.LIMIT_UP_RATIO, 2) > 5.0


def test_watcher_rejects_legacy_target(tmp_path, monkeypatch, capsys):
    """旧口径单（没有 price_base_close）必须拒绝，不能照错价买。"""
    _write_target(monkeypatch, tmp_path, {
        "code": "601188", "signal_day": "2026-11-10", "watch_day": None,
        "prev_close": 4.19, "buy_dip": -0.02, "limit_price": 4.11,
        "done": False, "skipped": False})
    assert watcher.plan_order() is None
    assert "price_base_close" in capsys.readouterr().out


def test_watcher_rejects_inconsistent_target(tmp_path, monkeypatch, capsys):
    _write_target(monkeypatch, tmp_path, {
        "code": "601188", "signal_day": "2026-11-10", "watch_day": None,
        "prev_close": 4.19, "price_base_close": 4.61, "buy_dip": -0.02,
        "limit_price": 4.52, "done": False, "skipped": False})
    assert watcher.plan_order() is None
    assert "基准不一致" in capsys.readouterr().out


# ------------------------------------------------------------------ 落盘一致性
def test_generated_order_and_target_are_consistent(rules):
    o = json.loads((ROOT / "data" / "paper_book" / "nextday_order.json").read_text(encoding="utf-8"))
    t = json.loads((ROOT / "data" / "paper_book" / "target.json").read_text(encoding="utf-8"))
    assert o["price_base"] == "signal_day_close"
    assert o["price_base_close"] == o["est_price"]
    assert o["limit_price"] == round(o["est_price"] * (1 + o["buy_dip"]), 2)
    assert o["limit_price"] > o["limit_down_ref"]
    assert t["prev_close"] == o["watch_prev_close"] == o["price_base_close"]
    assert t["limit_price"] == o["limit_price"]
    assert t["price_base_close"] == o["price_base_close"]
    assert o["buy_dip"] == rules["entry"]["buy_dip"]
