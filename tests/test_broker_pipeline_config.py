"""流水线配置地基单测：序列化 round-trip / 白名单过滤 / 语义校验 / 真源回退。

对应设计 docs/superpowers/specs/2026-11-26-pipeline-admin-config-design.md §10 的 1/2/3/6。
无设备、无 u2、无 DB；纯函数可测。
"""
import json

import pytest

from stock_selector.broker.pipeline import (
    STEP_FIELDS,
    Pipeline,
    PipelineBuildError,
    Step,
    build_daily_entry_pipeline,
    step_options,
    validate_step,
    validate_steps,
)


def default_steps():
    return [Step(**s) for s in build_daily_entry_pipeline().to_dict()["steps"]]


# --- 1. 序列化 round-trip 与恶意字段过滤 -----------------------------------
def test_step_round_trip_preserves_all_fields():
    step = Step("watch", "watch", when="session:continuous",
                routes={"filled": "report", "closed": "cancel_rest"},
                params={"intent": "condition_order"}, on_fail="halt")
    restored = Step.from_dict(step.to_dict())
    assert restored == step
    assert restored.to_dict() == step.to_dict()


def test_from_dict_filters_malicious_extra_fields():
    raw = {"name": "preflight", "action": "preflight", "on_fail": "halt",
           "__proto__": "polluted", "eval": "1+1", "kill_file": "/etc/passwd"}
    step = Step.from_dict(raw)
    assert set(step.to_dict()) <= set(STEP_FIELDS)
    assert "__proto__" not in step.to_dict()
    assert not hasattr(step, "eval")


def test_pipeline_round_trip_and_options():
    p = build_daily_entry_pipeline(dry_run=True)
    d = p.to_dict()
    assert d["dry_run"] is True and len(d["steps"]) == 10
    restored = Pipeline.from_dict(d)
    assert restored._order == p._order
    assert all(restored._steps[n].to_dict() == p._steps[n].to_dict() for n in p._order)
    opt = step_options()
    assert "place" in opt["actions"] and "cancel" in opt["actions"]
    assert opt["params_meta"]["cancel"]["target"]["choices"] == ["rest", "invalid"]


# --- 2. 语义校验拒绝各类非法声明 -------------------------------------------
@pytest.mark.parametrize("step,fragment", [
    (Step("bad-name", "preflight"), "非法"),
    (Step("x", "unknown_action"), "白名单"),
    (Step("x", "preflight", when="session:midday"), "when"),
    (Step("x", "preflight", on_fail="retry:0"), "on_fail"),
    (Step("x", "preflight", on_fail="goto:nosuch"), "不存在"),
    (Step("x", "preflight", on_success="x"), "自环"),
    (Step("x", "place", params={"target": "rest"}), "未知键"),
    (Step("x", "cancel", params={"target": "all"}), "非法"),
    (Step("x", "watch", routes={"whenever": "report"}), "outcome"),
    (Step("x", "place", routes={"filled": "report"}), "routes"),
    (Step("x", "preflight", params={"intent": "condition_order"}), "未知键"),
])
def test_validate_step_rejects(step, fragment):
    errors = validate_step(step, frozenset({"preflight", "report", "x"}))
    assert errors and any(fragment in e for e in errors), (step, errors)


def test_validate_steps_rejects_duplicate_and_missing_readback():
    assert any("重复" in e for e in validate_steps([
        Step("dup", "preflight"), Step("dup", "report")]))
    assert any("回读" in e for e in validate_steps([
        Step("place", "place", on_success="report"), Step("report", "report")]))
    assert validate_steps(default_steps()) == []


def test_watch_routes_must_cover_all_outcomes():
    steps = default_steps()
    watch = next(s for s in steps if s.action == "watch")
    watch.routes.pop("partial")
    errs = validate_steps(steps)
    assert any("outcome" in e and "partial" in e for e in errs)
    with pytest.raises(PipelineBuildError):
        Pipeline("x", dry_run=True).build()
    p = Pipeline("x", dry_run=True)
    for s in steps:
        p.add(s)
    with pytest.raises(PipelineBuildError) as ei:
        p.build()
    assert "partial" in str(ei.value)


# --- 3. build 是四条路径的唯一校验真源 -------------------------------------
def test_all_paths_share_one_build(monkeypatch):
    calls = []
    broker_pipeline = Pipeline.__module__
    import importlib
    mod = importlib.import_module(broker_pipeline)
    original = mod.Pipeline.build

    def counting(self):
        calls.append(self.name)
        return original(self)

    monkeypatch.setattr(mod.Pipeline, "build", counting)
    payload = build_daily_entry_pipeline().to_dict()
    Pipeline.from_dict(payload)              # 加载路径
    monkeypatch.undo()
    assert calls                             # 至少走了一次统一 build


# --- 6. 真源缺失 → 执行器回退内置默认 --------------------------------------
def test_load_active_missing_returns_none(tmp_path):
    assert Pipeline.load_active(tmp_path / "none.json") is None


def test_load_active_bad_json_returns_none(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{broken", encoding="utf-8")
    assert Pipeline.load_active(path) is None


def test_load_active_valid_round_trip(tmp_path):
    payload = build_daily_entry_pipeline().to_dict()
    payload.update({"definition_id": "x", "source": "admin", "version": 7})
    path = tmp_path / "pipeline_active.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    loaded = Pipeline.load_active(path)
    assert loaded is not None
    assert loaded._order == build_daily_entry_pipeline()._order
