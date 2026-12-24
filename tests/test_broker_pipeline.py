"""tests/test_broker_pipeline.py — 编排层单测，对齐设计文档 §8 的 10 条验收线。

无 u2、无平板：全部用 FakeActions 注入，不碰真实设备、不写任何账本。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from stock_selector.broker.pipeline import (
    ALLOWED_ACTIONS,
    Pipeline,
    PipelineBuildError,
    Step,
    WatchDecision,
    build_daily_entry_pipeline,
)
from stock_selector.broker.trading import TradeIntent, TradeResult

REPO = Path(__file__).resolve().parents[1]
RULES = {
    "status": "ACTIVE",
    "version": "test",
    "exit": {"stop_pct": -0.05},     # 复用真源口径
}


def make_intent(code="002419", side="buy", price=5.23, qty=2100):
    return TradeIntent(side=side, code=code, name="测试", price=price, qty=qty, source="test")


def ok_result(action):
    return TradeResult(ok=True, action=action, dry_run=True, parsed={"orders": []})


class FakeActions:
    """可编排的假动作层：记录所有调用，不碰设备。"""

    def __init__(self, *, cancel_fail: bool = False):
        self.calls: list[tuple] = []
        self.cancel_fail = cancel_fail
        self.recipe = FakeRecipe()

    def view_positions(self, *, dry_run=True):
        self.calls.append(("positions", dry_run))
        return ok_result("positions")

    def view_orders(self, *, dry_run=True):
        self.calls.append(("view_orders", dry_run))
        return ok_result("orders")

    def place_order(self, intent, *, dry_run=True):
        self.calls.append(("place", intent.code, dry_run))
        return ok_result("place")

    def cancel_order(self, intent_or_code, *, dry_run=True):
        code = intent_or_code if isinstance(intent_or_code, str) else intent_or_code.code
        self.calls.append(("cancel", code, dry_run))
        if self.cancel_fail:
            return TradeResult(ok=False, action="cancel", dry_run=dry_run,
                               error="撤单失败")
        return ok_result("cancel")

    def guard(self):
        self.calls.append(("guard",))


class FakeRecipe:
    calibration = "unverified_p0_pending"

    def is_calibrated(self):
        return False


# 1) 默认 dry-run：整条流水线跑完不产生真实写动作
def test_default_dry_run_no_writes():
    acts = FakeActions()
    p = build_daily_entry_pipeline(actions=acts, rules=RULES, kill_file=None)
    run = p.run([make_intent()], watch_decisions=[WatchDecision("closed")])
    assert run.dry_run is True
    assert not run.halted
    # dry-run 仍演练调用动作层（验证流程与字段），但每个调用都带 dry_run=True，
    # 由动作层保证不真点按钮 —— 这是「演练不走捷径」的设计，不是零调用。
    writes = [c for c in acts.calls if c[0] in ("place", "cancel")]
    assert writes, "dry-run 应演练写动作流程"
    assert all(c[-1] is True for c in writes)
    assert run.events[0].step == "preflight"


# 2) step 组合：删/换/改路由 → 行为随之改变
def test_step_composition_changes_behavior():
    acts = FakeActions()
    p = Pipeline("custom", dry_run=True, actions=acts, rules=RULES, kill_file=None)
    p.add(Step("preflight", "preflight", on_fail="halt"))
    p.add(Step("read_orders", "read_orders", on_fail="halt"))
    p.add(Step("report", "report"))
    run = p.build().run([])
    assert not run.halted
    assert [e.step for e in run.events] == ["preflight", "read_orders", "report"]
    assert any(c[0] == "view_orders" for c in acts.calls)
    assert not any(c[0] == "view_orders" for c in FakeActions().calls)


# 3) 缺回读 step → 构建期拒绝
@pytest.mark.parametrize("action", ["place", "cancel"])
def test_build_rejects_missing_readback(action):
    p = Pipeline("bad", dry_run=True, actions=FakeActions(), rules=RULES, kill_file=None)
    p.add(Step("w", action, on_success="report")).add(Step("report", "report"))
    with pytest.raises(PipelineBuildError, match="缺少 read_orders"):
        p.build()


def test_build_rejects_unknown_action_and_bad_route():
    p = Pipeline("bad2", dry_run=True, actions=FakeActions(), rules=RULES, kill_file=None)
    p.add(Step("x", "not_an_action"))
    with pytest.raises(PipelineBuildError, match="白名单"):
        p.build()
    p2 = Pipeline("bad3", dry_run=True, actions=FakeActions(), rules=RULES, kill_file=None)
    p2.add(Step("x", "read_orders", on_success="ghost"))
    with pytest.raises(PipelineBuildError, match="不存在"):
        p2.build()


# 4) KILL 存在 → 任何 step 组合都 halted
def test_kill_file_halts_everything(tmp_path):
    kill = tmp_path / "KILL"
    kill.write_text("stop")
    acts = FakeActions()
    p = Pipeline("kill", dry_run=True, actions=acts, rules=RULES, kill_file=kill)
    p.add(Step("preflight", "preflight")).add(Step("report", "report"))
    run = p.build().run([])
    assert run.halted
    assert "总闸" in run.halt_reason
    assert len(run.events) == 1                # 后续 step 未执行


# 5) halted 后所有后续 step 不执行
def test_halted_stops_all_following_steps():
    acts = FakeActions()
    p = Pipeline("halt", dry_run=True, actions=acts, rules=RULES, kill_file=None)
    p.add(Step("preflight", "preflight", on_fail="halt"))
    p.add(Step("read_orders", "read_orders")).add(Step("report", "report"))
    run = p.build().run([])                    # rules 为空 → preflight halted
    # 这里 rules 已注入，改用坏路由制造 halted
    p2 = Pipeline("halt2", dry_run=True, actions=acts, rules={}, kill_file=None)
    p2.add(Step("preflight", "preflight", on_fail="halt")).add(Step("report", "report"))
    run2 = p2.build().run([])
    assert run2.halted and len(run2.events) == 1
    assert run2.events[0].halted is True


# 6) partial → 剩余保持挂单，无 cancel 写动作
def test_partial_keeps_rest():
    acts = FakeActions()
    p = build_daily_entry_pipeline(actions=acts, rules=RULES, kill_file=None)
    run = p.run([make_intent()], watch_decisions=[
        WatchDecision("partial", filled_codes=("002419",)),
    ])
    assert not run.halted
    assert run.cancelled == []                 # D7: partial 不撤剩余
    assert [e.step for e in run.events][-1] == "report"
    assert not any(c[0] == "cancel" for c in acts.calls)


# 7) invalid（现价≤止损线）→ 撤未成交单
def test_invalid_cancel_unfilled():
    acts = FakeActions()
    p = build_daily_entry_pipeline(actions=acts, rules=RULES, kill_file=None)
    decision = WatchDecision("invalid", price=4.80, invalid_code="002419",
                             reason="现价跌破止损线")
    run = p.run([make_intent()], watch_decisions=[decision])
    assert not run.halted, run.halt_reason
    assert run.cancelled == ["002419"]
    assert any(c[0] == "cancel" for c in acts.calls)


def test_invalid_rejects_price_above_stopline():
    acts = FakeActions()
    p = build_daily_entry_pipeline(actions=acts, rules=RULES, kill_file=None)
    decision = WatchDecision("invalid", price=5.20, invalid_code="002419")  # 5.20 > 4.9685
    run = p.run([make_intent()], watch_decisions=[decision])
    assert run.halted
    assert "止损线不符" in run.halt_reason


# 8) 撤单二次回读仍见单 → halt + 告警事件
def test_cancel_failure_halts():
    acts = FakeActions(cancel_fail=True)
    p = build_daily_entry_pipeline(actions=acts, rules=RULES, kill_file=None)
    run = p.run([make_intent()], watch_decisions=[WatchDecision("closed")])
    assert run.halted
    assert any(e.halted and e.step == "cancel_rest" for e in run.events)


# 9) 权限隔离：编排模块不 import UIDriver 写方法
def test_pipeline_does_not_import_uia_driver():
    src = (REPO / "stock_selector" / "broker" / "pipeline.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
        elif isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
    assert not any("uia_driver" in m for m in imported), imported
    assert "trading" in " ".join(imported)


# 10) 真实条件单 3 笔跑 dry-run，事件流完整、价量原样搬运
def test_real_condition_orders_dry_run():
    from stock_selector.broker.trading import ConditionOrderFeed
    feed = ConditionOrderFeed()
    intents = feed.load()
    assert len(intents) == 3
    acts = FakeActions()
    p = build_daily_entry_pipeline(actions=acts, rules=RULES, kill_file=None)
    run = p.run(intents, watch_decisions=[WatchDecision("closed")])
    assert not run.halted, run.halt_reason
    assert {i.code for i in run.placed} == {"002164", "588780", "002419"}
    # 价量原样搬运
    by_code = {i.code: i for i in run.placed}
    assert (by_code["002419"].price, by_code["002419"].qty) == (5.23, 2100)
    assert (by_code["002164"].price, by_code["002164"].qty) == (22.04, 400)
    # 事件流完整
    names = [e.step for e in run.events]
    assert names[0] == "preflight" and names[-1] == "report"
    assert "verify_place" in names and "verify_cancel_rest" in names


# 补充：when 条件跳过 step
def test_when_skips_step():
    acts = FakeActions()
    p = Pipeline("when", dry_run=True, actions=acts, rules=RULES, kill_file=None)
    p.add(Step("preflight", "preflight"))
    p.add(Step("place", "place", when="session:continuous", on_success="verify"))
    p.add(Step("verify", "read_orders"))
    run = p.build().run([make_intent()], watch_decisions=[])
    assert any(e.skipped and e.step == "place" for e in run.events)
    assert not any(c[0] == "place" for c in acts.calls)


# 补充：白名单完整性
def test_allowed_actions_contract():
    assert ALLOWED_ACTIONS == frozenset({
        "preflight", "read_positions", "read_orders", "place", "cancel", "watch", "report",
    })
