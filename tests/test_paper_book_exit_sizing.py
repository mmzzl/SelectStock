"""「具体卖多少」= 卖多少**股**（用户 2026-11-09 23:15 澄清，否定 22:55 的误解）。

用户原话：「盯盘的时候，要进行计算呀，你要猜当前价格能到多少，而不是看到什么价格就卖呀」。
这里钉住四件事：
  1. 盘中先估目标价 ceiling（涨停硬顶 / 剩余振幅 / 剩余时间 / 强度因子）；
  2. 再按已兑现进度 progress 用阶梯决定累计应卖比例，算成股数；
  3. 结算真的只卖一部分、保留剩余持仓，且同一天不会重复卖；
  4. 规则真源把「按成交价理解 / 默认全仓」明确标为作废，不许被旧实现盖回去。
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

from scripts import paper_book as pb                                  # noqa: E402
from scripts import paper_exit_planner as ep                            # noqa: E402
from scripts import paper_watcher as watcher                            # noqa: E402

CB = 19.6298           # 002811 真实含费成本
ENTRY = 19.62
FLOOR = pb.breakeven_price(CB)


@pytest.fixture(scope="module")
def rules():
    return pb.active_rules()


@pytest.fixture
def holding():
    return {"code": "002811", "name": "", "qty": 1200, "orig_qty": 1200,
            "sold_qty": 0, "entry": ENTRY, "cost_basis": CB,
            "buy_date": "2026-11-06", "signal_day": "2026-11-05"}


def quote(price, high, low, *, prev_close=21.80, limit_up=23.98,
          vol_ratio=1.0, out_v=25000, in_v=25000, avg=None, at_limit_up=False):
    """假行情。2026-11-12 23:05 起卖出也要过 execution.quote_validity，所以
    volume / limit_down / quote_time 必须给全（真实腾讯快照这三个字段都有），
    否则 run_sell_round 会按「无成交量」直接拦下，测的就不是分档逻辑了。"""
    return {"price": price, "prev_close": prev_close, "high": high, "low": low,
            "limit_up": limit_up, "limit_down": round(prev_close * 0.9, 2),
            "volume": 1_000_000, "at_limit_up": at_limit_up, "vol_ratio": vol_ratio,
            "outer_volume": out_v, "inner_volume": in_v,
            "avg_price": avg if avg is not None else price}


# ------------------------------------------------------------------ 规则真源
def test_rules_record_the_23_15_clarification(rules):
    c = rules["clarification_2026_11_09_23_15"]
    assert "卖多少" in c["correct_meaning"] and "股" in c["correct_meaning"]
    assert "成交价" in c["wrong_meaning_superseded"]
    assert any("止损 -5%" in x for x in c["still_valid"])
    assert any("价格达到" in x for x in c["still_valid"])


def test_rules_supersede_the_wrong_22_55_interpretation(rules):
    bad = [s for s in rules["supersedes"] if "22:55" in s["version"]]
    assert len(bad) == 1 and "SUPERSEDED" in bad[0]["status"]
    assert any("全仓卖出" in x for x in bad[0]["rules"])
    blob = "\n".join(rules["do_not_regress_from"])
    assert "按成交价理解" in blob
    assert "watched_sell_price" in blob


def test_sizing_params_are_in_the_single_source_of_truth(rules):
    sz = rules["exit"]["sizing"]
    assert sz["enabled"] is True
    assert sz["sealed_full_exit"] is True
    assert sz["lot"] == 100
    assert [s["cum_ratio"] for s in sz["ladder"]] == [0.25, 0.5, 0.75, 1.0]
    assert sz["module"] == "scripts/paper_exit_planner.py"


# ------------------------------------------------------------------ 目标价预测
def test_limit_up_sealed_means_today_is_capped_and_full_exit(rules, holding):
    """11-09 真实快照：涨停封板 22.59 => 剩余空间 0 => 全清（与已落账结论一致）。"""
    q = quote(22.59, 22.59, 20.96, prev_close=20.54, limit_up=22.59,
              vol_ratio=0.17, out_v=17594, in_v=35768, avg=22.19, at_limit_up=True)
    p = ep.build_exit_plan(q, holding, rules, amp_pct=8.902, elapsed=1.0)
    assert p["ceiling"] == pytest.approx(22.59)
    assert p["progress"] == 1.0 and p["target_cum_ratio"] == 1.0
    assert p["sell_qty"] == 1200 and p["remaining_qty"] == 0
    assert "涨停封板" in p["why"]["reason"]


def test_early_move_sells_only_a_quarter(rules, holding):
    """刚过保本、早盘、还有大半振幅没走 => 只卖 1/4，留仓博剩余空间。"""
    q = quote(19.85, 19.86, 19.80, avg=19.83)
    p = ep.build_exit_plan(q, holding, rules, amp_pct=8.902, elapsed=0.02)
    assert p["progress"] < 0.25
    assert p["target_cum_ratio"] == 0.25
    assert p["sell_qty"] == 300 and p["remaining_qty"] == 900


def test_mid_morning_strong_move_sells_half_not_all(rules, holding):
    """10:30 放量站上均价线，还没走完 => 卖 1/2，而不是见价全卖。"""
    q = quote(20.50, 20.60, 19.62, vol_ratio=1.4, out_v=30000, in_v=20000, avg=20.30)
    p = ep.build_exit_plan(q, holding, rules, amp_pct=8.902, elapsed=0.25)
    assert 0.25 < p["progress"] < 0.6
    assert p["target_cum_ratio"] == 0.5
    assert p["sell_qty"] == 600 and p["remaining_qty"] == 600


def test_fading_move_cashes_out(rules, holding):
    """冲高回落 + 缩量 + 破均价线 + 尾盘 => 上面没空间了，全清。"""
    q = quote(20.10, 21.29, 19.62, vol_ratio=0.5, out_v=10000, in_v=40000, avg=20.60)
    p = ep.build_exit_plan(q, holding, rules, amp_pct=8.902, elapsed=0.75)
    assert p["target_cum_ratio"] == 1.0 and p["sell_qty"] == 1200
    assert p["why"]["strength"]["fading"] is True


def test_no_sell_below_breakeven(rules, holding):
    q = quote(19.60, 19.70, 19.50)
    assert ep.build_exit_plan(q, holding, rules, amp_pct=8.902) is None


# ------------------------------------------------------------------ 坍缩持有（2026-11-27）
def test_collapsed_target_holds_instead_of_full_exit(rules):
    """002727 真实场景：振幅用尽、目标价坍缩到现价 → 没达成目标，继续持有。"""
    h = {"code": "002727", "qty": 2300, "orig_qty": 2300, "sold_qty": 0,
         "cost_basis": 13.3267, "entry": 13.32}
    q = quote(13.36, 13.36, 12.81, prev_close=13.25, limit_up=14.58,
              vol_ratio=1.03, out_v=67165, in_v=56140, avg=13.01)
    assert ep.build_exit_plan(q, h, rules, amp_pct=3.561, elapsed=0.63) is None
    ceiling, why = ep.estimate_ceiling(q, 3.561, rules["exit"]["sizing"], elapsed=0.63)
    assert why["collapsed"] is True and why["left_amp_pct"] == 0.0


def test_collapse_hold_does_not_break_sealed_or_fading_full_exit(rules, holding):
    """封板全清与冲高回落全清是两个已验证行为，collapse_hold 不得误伤。"""
    sealed = quote(22.59, 22.59, 20.96, prev_close=20.54, limit_up=22.59,
                   vol_ratio=0.17, out_v=17594, in_v=35768, avg=22.19, at_limit_up=True)
    p1 = ep.build_exit_plan(sealed, holding, rules, amp_pct=8.902, elapsed=1.0)
    assert p1["target_cum_ratio"] == 1.0 and p1["sell_qty"] == 1200
    fade = quote(20.10, 21.29, 19.62, vol_ratio=0.5, out_v=10000, in_v=40000, avg=20.60)
    p2 = ep.build_exit_plan(fade, holding, rules, amp_pct=8.902, elapsed=0.75)
    assert p2["target_cum_ratio"] == 1.0 and p2["why"]["strength"]["fading"] is True


def test_collapse_hold_is_driven_by_rules_not_hardcoded(rules):
    """关掉真源的 collapse_hold，坍缩场景必须恢复旧的卖出行为（防第二份口径）。"""
    h = {"code": "002727", "qty": 2300, "orig_qty": 2300, "sold_qty": 0,
         "cost_basis": 13.3267, "entry": 13.32}
    q = quote(13.36, 13.36, 12.81, prev_close=13.25, limit_up=14.58,
              vol_ratio=1.03, out_v=67165, in_v=56140, avg=13.01)
    fake = copy.deepcopy(rules)
    fake["exit"]["sizing"]["collapse_hold"]["enabled"] = False
    p = ep.build_exit_plan(q, h, fake, amp_pct=3.561, elapsed=0.63)
    assert p is not None and p["target_cum_ratio"] == 1.0


def test_early_session_tiny_range_does_not_fake_a_pullback(rules):
    """开盘几分钟 high≈low 时，分母趋零会算出假的「冲高回落」，必须不判。"""
    q = quote(20.50, 20.51, 20.50, avg=20.50)
    _, why = ep.estimate_ceiling(q, 8.902, rules["exit"]["sizing"], elapsed=0.02)
    assert why["strength"]["fading"] is False


def test_ladder_is_driven_by_rules_not_hardcoded(rules):
    """改假规则的阶梯，结果必须跟着变 —— 防止代码里藏第二份口径。"""
    fake = copy.deepcopy(rules)
    fake["exit"]["sizing"]["ladder"] = [
        {"max_progress": 0.30, "cum_ratio": 0.10},
        {"max_progress": 1.01, "cum_ratio": 1.00}]
    h = {"code": "002811", "qty": 1000, "orig_qty": 1000, "sold_qty": 0, "cost_basis": CB}
    q = quote(19.85, 19.86, 19.80, avg=19.83)
    p = ep.build_exit_plan(q, h, fake, amp_pct=8.902, elapsed=0.02)
    assert p["target_cum_ratio"] == 0.10 and p["sell_qty"] == 100


def test_session_elapsed_boundaries():
    from datetime import time as t
    assert ep.session_elapsed(t(9, 0)) == 0.0
    assert ep.session_elapsed(t(11, 30)) == 0.5
    assert ep.session_elapsed(t(13, 0)) == 0.5
    assert ep.session_elapsed(t(15, 0)) == 1.0


# ------------------------------------------------------------------ 决策落盘 / 取价
def test_exit_plan_file_feeds_both_price_and_plan(tmp_path, monkeypatch, rules):
    monkeypatch.setattr(pb, "BOOK_DIR", tmp_path)
    monkeypatch.setattr(pb, "EXIT_PLAN_DIR", tmp_path / "exit_plans")
    d = tmp_path / "exit_plans"
    d.mkdir()
    plan = {"code": "002811", "price": 20.50, "sell_qty": 600,
            "ceiling": 21.54, "progress": 0.45, "target_cum_ratio": 0.5,
            "breakeven": FLOOR, "why": {"reason": "test"}}
    (d / "2026-11-09.json").write_text(
        json.dumps({"date": "2026-11-09", "code": "002811", "exit_plan": plan}),
        encoding="utf-8")
    assert pb.exit_plan_quote("2026-11-09", "002811")["sell_qty"] == 600
    assert pb.exit_plan_quote("2026-11-09", "603366") == {}
    assert pb.watched_sell_price("2026-11-09", "002811", 22.59) == 20.50
    bdf = pd.DataFrame([{"date": "2026-11-09", "code": "002811", "high": 22.59,
                         "low": 20.96, "close": 22.59}])
    out = pb.resolve_exit_plan("2026-11-09", "002811", {"code": "002811", "qty": 1200,
                               "orig_qty": 1200, "sold_qty": 0, "cost_basis": CB},
                               20.50, bdf, rules)
    assert out["sell_qty"] == 600 and "watcher" in out["source"]


def test_watcher_writes_standalone_plan_and_never_regresses(tmp_path, monkeypatch, rules, holding):
    """决策写独立文件（intraday 会被 14:57 复盘覆盖），且比例回落时不回退。

    2026-11-12 05:45 起 watcher 默认触价即落账；本用例用真源开关关掉
    intraday_fill，验证旧的「只算不记账」路径仍可用于排障（防漂移）。
    """
    monkeypatch.setattr(watcher, "EXIT_PLAN_DIR", tmp_path)
    monkeypatch.setattr(watcher, "today", lambda: "2026-11-09")
    monkeypatch.setattr(watcher.planner, "recent_amplitude", lambda *a, **k: 8.902)
    monkeypatch.setattr(ep, "session_elapsed", lambda *a, **k: 0.25)   # 固定为 10:30
    monkeypatch.setattr(watcher, "quote_is_fresh", lambda *a, **k: True)
    # 2026-12-16：本用例测旧『只算不记账』排障路径，隔离概率区间分时接口
    monkeypatch.setattr(watcher.range_pricing, "fetch_minute_series", lambda *a, **k: [])
    monkeypatch.setattr(watcher, "load_state",
                        lambda: {"cash": 1444.228, "holding": dict(holding)})
    fake = copy.deepcopy(rules)
    fake["execution"]["intraday_fill"]["enabled"] = False
    q_strong = quote(20.50, 20.60, 19.62, vol_ratio=1.4, out_v=30000, in_v=20000, avg=20.30)
    monkeypatch.setattr(watcher, "fetch_quote", lambda c: q_strong)
    p1 = watcher.run_sell_round(holding, fake, {})
    assert p1["decision_only"] is True and p1["plan"]["sell_qty"] == 600
    f = tmp_path / "2026-11-09.json"
    assert f.exists() and json.loads(f.read_text(encoding="utf-8"))["code"] == "002811"
    # 之后行情走弱，累计比例更低 => 不覆盖、不回退
    q_weak = quote(19.80, 19.86, 19.75, avg=19.79)
    monkeypatch.setattr(watcher, "fetch_quote", lambda c: q_weak)
    p2 = watcher.run_sell_round(holding, fake, {})
    assert p2["target_cum_ratio"] == 0.5
    assert json.loads(f.read_text(encoding="utf-8"))["exit_plan"]["sell_qty"] == 600


# ------------------------------------------------------------------ 结算：部分卖出
def _bars(rows):
    return pd.DataFrame([
        {"date": d, "code": "002811", "open": lo, "high": hi, "low": lo, "close": cl}
        for d, hi, lo, cl in rows])


@pytest.fixture
def tmp_books(tmp_path, monkeypatch, holding):
    (tmp_path / "exit_plans").mkdir()
    monkeypatch.setattr(pb, "BOOK_DIR", tmp_path)
    monkeypatch.setattr(pb, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(pb, "BOOK", tmp_path / "book.jsonl")
    monkeypatch.setattr(pb, "EXIT_PLAN_DIR", tmp_path / "exit_plans")
    monkeypatch.setattr(pb.planner, "recent_amplitude", lambda *a, **k: 8.902)
    pb.STATE.write_text(json.dumps({"cash": 1444.228, "start_equity": 25000,
                                    "started": "x", "holding": copy.deepcopy(holding)},
                                   ensure_ascii=False), encoding="utf-8")
    return tmp_path


def _write_plan(tmp_path, **kw):
    plan = {"code": "002811", "price": kw.get("price", 22.59),
            "sell_qty": kw.get("sell_qty", 300), "ceiling": 21.5434,
            "progress": 0.449, "target_cum_ratio": 0.5, "breakeven": FLOOR,
            "amp_pct": 8.902, "why": {"reason": "盘中计算"}}
    (tmp_path / "exit_plans" / "2026-11-09.json").write_text(
        json.dumps({"date": "2026-11-09", "code": "002811", "exit_plan": plan}),
        encoding="utf-8")


def test_settle_sells_only_part_and_keeps_holding(tmp_books, monkeypatch):
    monkeypatch.setattr(pb, "bars", lambda *a, **k: _bars([
        ("2026-11-06", 21.29, 19.62, 20.54),
        ("2026-11-09", 22.59, 20.96, 22.59)]))
    _write_plan(tmp_books)
    monkeypatch.setattr(sys, "argv", ["paper_book.py", "--settle"])
    assert pb.main() == 0
    st = pb.load_state()
    h = st["holding"]
    assert h is not None and h["qty"] == 900 and h["sold_qty"] == 300
    assert h["last_exit_day"] == "2026-11-09"
    assert st["cash"] > 1444.228
    rec = [json.loads(x) for x in pb.BOOK.read_text(encoding="utf-8").splitlines()][-1]
    assert rec["qty"] == 300 and rec["remaining_qty"] == 900
    assert rec["exit_plan"]["source"].startswith("watcher")
    assert "目标价" in rec["note"]


def test_settle_is_idempotent_same_day(tmp_books, monkeypatch):
    monkeypatch.setattr(pb, "bars", lambda *a, **k: _bars([
        ("2026-11-06", 21.29, 19.62, 20.54),
        ("2026-11-09", 22.59, 20.96, 22.59)]))
    _write_plan(tmp_books)
    monkeypatch.setattr(sys, "argv", ["paper_book.py", "--settle"])
    pb.main()
    before = pb.BOOK.read_text(encoding="utf-8")
    pb.main()                       # 同一天重跑，不能重复卖
    assert pb.BOOK.read_text(encoding="utf-8") == before
    assert pb.load_state()["holding"]["qty"] == 900


def test_manual_sell_price_still_clears_all(tmp_books, monkeypatch):
    """11-09 那笔的兼容路径：人工指定涨停价 => 全清。"""
    monkeypatch.setattr(pb, "bars", lambda *a, **k: _bars([
        ("2026-11-06", 21.29, 19.62, 20.54),
        ("2026-11-09", 22.59, 20.96, 22.59)]))
    monkeypatch.setattr(sys, "argv", ["paper_book.py", "--settle", "--sell-price", "22.59"])
    pb.main()
    st = pb.load_state()
    assert st["holding"] is None and st["cash"] == pytest.approx(28525.12, abs=0.02)
    rec = [json.loads(x) for x in pb.BOOK.read_text(encoding="utf-8").splitlines()][-1]
    assert rec["qty"] == 1200 and rec["realized"] == pytest.approx(3525.13, abs=0.02)


def test_no_sizing_switch_clears_all(tmp_books, monkeypatch):
    monkeypatch.setattr(pb, "bars", lambda *a, **k: _bars([
        ("2026-11-06", 21.29, 19.62, 20.54),
        ("2026-11-09", 22.59, 20.96, 22.59)]))
    _write_plan(tmp_books)
    monkeypatch.setattr(sys, "argv", ["paper_book.py", "--settle", "--no-sizing"])
    pb.main()
    assert pb.load_state()["holding"] is None


def test_stop_loss_ignores_ladder_and_clears_all(tmp_books, monkeypatch):
    monkeypatch.setattr(pb, "bars", lambda *a, **k: _bars([
        ("2026-11-06", 21.29, 19.62, 20.54),
        ("2026-11-09", 19.0, ENTRY * 0.95 - 0.01, 18.70)]))
    _write_plan(tmp_books)
    monkeypatch.setattr(sys, "argv", ["paper_book.py", "--settle"])
    pb.main()
    assert pb.load_state()["holding"] is None
    rec = [json.loads(x) for x in pb.BOOK.read_text(encoding="utf-8").splitlines()][-1]
    assert rec["reason"] == "止损" and rec["qty"] == 1200


def test_after_day_does_not_reset_expiry_count(rules):
    """跳过已处理日后，持有天数仍按完整序列算，第 10 日到期不能被拖后。"""
    # 必须用 ISO 日期：after_day 是字符串比较，"d10" < "d3" 会误判
    rows = [("2026-11-06", 19.8, 19.62, 19.7)]
    rows += [(f"2026-11-{i + 6:02d}", 19.5, 19.3, 19.4) for i in range(1, 11)]
    ex, reason, _ = pb.plan_exit(_bars(rows), ENTRY, -0.05, 10,
                                 cost_basis=CB, quotes={}, after_day="2026-11-09")
    assert reason == "到期" and str(ex["date"]) == "2026-11-16"
