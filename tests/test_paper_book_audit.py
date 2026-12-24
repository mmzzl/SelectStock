"""账本一致性自检的防漂移测试（2026-11-28 口径，真源 reliability.book_audit）。

钉住：
 1. 自洽账本通过；现金漂移 / 有持仓无买入流水 / 委托单定价错位都能报出；
 2. 历史回填流水（state.started 之前）不参与现金重放，不误报；
 3. 注入假规则（关开关 / 改阈值）行为跟着变。
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import paper_book_audit as audit_mod   # noqa: E402
from scripts import paper_book as pb                # noqa: E402


@pytest.fixture(scope="module")
def rules():
    return pb.active_rules()


def state(cash=10000.0, holding=None):
    return {"cash": cash, "start_equity": 10000.0,
            "started": "2026-11-06T09:15:07", "holding": holding}


def target(base=10.0, dip=-0.02, limit=None):
    return {"code": "600001", "price_base_close": base, "prev_close": base,
            "buy_dip": dip, "limit_price": round(base * (1 + dip), 2) if limit is None else limit}


def test_clean_book_passes(rules):
    rows = [
        {"kind": "buy", "date": "2026-11-06", "code": "600001", "qty": 900,
         "price": 10.0, "fee": 9.0, "cost_basis": 10.01,
         "realized": 0},
        {"kind": "sell", "date": "2026-11-07", "code": "600001", "qty": 900,
         "price": 11.0, "realized": 891.0},
    ]
    # cash = 10000 + 891 = 10891（空仓）
    r = audit_mod.audit(rows, state(cash=10891.0), target(), rules, start_cash=10000.0)
    assert r["ok"] is True and not r["problems"]


def test_cash_drift_detected(rules):
    rows = [{"kind": "sell", "date": "2026-11-07", "code": "600001",
             "qty": 900, "price": 11.0, "realized": 500.0}]
    r = audit_mod.audit(rows, state(cash=9999.0), target(), rules, start_cash=10000.0)
    assert r["ok"] is False
    assert any("现金重放" in p for p in r["problems"])


def test_holding_without_buy_detected(rules):
    h = {"code": "600999", "qty": 500, "cost_basis": 10.0}
    # cash 用口径：10000 - 500*10 = 9500
    r = audit_mod.audit([], state(cash=9500.0, holding=h), target(), rules,
                        start_cash=10000.0)
    assert r["ok"] is False
    assert any("无对应未作废 buy" in p for p in r["problems"])


def test_target_price_mismatch_detected(rules):
    bad = target(base=10.0, dip=-0.02, limit=9.00)  # 应为 9.80
    r = audit_mod.audit([], state(cash=10000.0), bad, rules, start_cash=10000.0)
    assert r["ok"] is False
    assert any("定价不自洽" in p for p in r["problems"])


def test_sell_before_buy_detected(rules):
    rows = [
        {"kind": "sell", "date": "2026-11-07", "code": "600001", "qty": 100,
         "price": 11.0, "realized": 100.0},
        {"kind": "buy", "date": "2026-11-08", "code": "600001", "qty": 100,
         "price": 10.0, "fee": 1.0, "realized": 0},
    ]
    r = audit_mod.audit(rows, state(cash=10100.0), target(), rules, start_cash=10000.0)
    assert r["ok"] is False
    assert any("最早卖日" in p for p in r["problems"])


def test_injected_fake_rules_toggle(rules):
    """注入假规则：关掉自检开关，任何漂移都应放行（证明代码没藏第二份口径）。"""
    fake = copy.deepcopy(rules)
    fake["reliability"]["book_audit"]["enabled"] = False
    r = audit_mod.audit([], state(cash=0.0), target(), fake, start_cash=10000.0)
    assert r["ok"] is True and r["summary"] == "自检未启用"


def test_replay_ignores_pre_start_backfill(rules):
    """历史回填流水（started 之前）不进现金重放——audit 内部按 started 过滤。"""
    rows = [
        {"kind": "buy", "date": "2026-06-01", "code": "300598", "qty": 700,
         "price": 34.15, "realized": 0},
        {"kind": "sell", "date": "2026-06-11", "code": "300598", "qty": 700,
         "price": 30.88, "realized": -2322.59},
        {"kind": "sell", "date": "2026-11-07", "code": "600001", "qty": 900,
         "price": 11.0, "realized": 500.0},
    ]
    r = audit_mod.audit(rows, state(cash=10500.0), target(), rules, start_cash=10000.0)
    assert r["ok"] is True   # 只算 11-07 那笔 +500，忽略 6 月的回填
