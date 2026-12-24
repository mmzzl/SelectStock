"""盘中触价即成交 / 18:10 幂等兜底的防漂移测试（2026-11-12 05:45 口径）。

钉住四件事：
  1. 落账纯函数：现金、持仓、sold_qty、realized 算得对，全清/部分卖/超额拒绝；
  2. 止损线、成交价钳制、幂等闸都跟真源走（注入假规则行为跟着变）；
  3. watcher 的 run_sell_round 触价**立刻写 book.jsonl / state.json** 并推 exit_filled，
     同一累计比例不会重复卖；关掉开关就退回「只算不记账」；
  4. 18:10 --settle 当天已有盘中成交时直接跳过，绝不重复卖。
"""
from __future__ import annotations

import copy
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import paper_book as pb                   # noqa: E402
from scripts import paper_exit_fill as ef              # noqa: E402
from scripts import paper_watcher as pw                # noqa: E402
from scripts.paper_book import active_rules            # noqa: E402

DAY = "2026-11-12"
H = {"code": "601188", "name": "龙江交通", "qty": 6600, "orig_qty": 6600,
     "sold_qty": 0, "entry": 4.31, "cost_basis": 4.3122,
     "buy_date": "2026-11-11", "signal_day": "2026-11-10"}


@pytest.fixture(scope="module")
def rules():
    return active_rules()


# ------------------------------------------------------------------ 落账纯函数
def test_execute_sell_partial(rules):
    st = {"cash": 64.897, "holding": dict(H)}
    rec = ef.execute_sell(st, st["holding"], qty=1600, price=4.37,
                          reason="止盈", day=DAY, rules=rules)
    assert rec["kind"] == "sell" and rec["qty"] == 1600
    assert rec["remaining_qty"] == 5000 and rec["sold_qty"] == 1600
    assert rec["source"] == "intraday" and rec["rule_version"] == rules["version"]
    assert st["holding"]["qty"] == 5000 and st["holding"]["sold_qty"] == 1600
    assert st["holding"]["last_exit_day"] == DAY
    net = 1600 * 4.37 * (1 - rules["cost"]["sell_total_pct"])
    assert rec["realized"] == pytest.approx(net - 1600 * 4.3122, abs=0.01)
    assert st["cash"] == pytest.approx(64.897 + net, abs=0.01)


def test_execute_sell_full_clear(rules):
    st = {"cash": 0.0, "holding": dict(H)}
    rec = ef.execute_sell(st, st["holding"], qty=6600, price=4.09,
                          reason="止损", day=DAY, rules=rules)
    assert st["holding"] is None and rec["remaining_qty"] == 0


def test_execute_sell_rejects_bad_qty(rules):
    st = {"cash": 0.0, "holding": dict(H)}
    with pytest.raises(ValueError):
        ef.execute_sell(st, st["holding"], qty=7000, price=4.37,
                        reason="止盈", day=DAY, rules=rules)
    with pytest.raises(ValueError):
        ef.execute_sell(st, st["holding"], qty=0, price=4.37,
                        reason="止盈", day=DAY, rules=rules)


def test_stop_line_follows_injected_rules(rules):
    assert ef.stop_line(H, rules) == pytest.approx(4.31 * 0.95, abs=1e-6)
    assert ef.is_stop_triggered(4.09, H, rules) is True
    assert ef.is_stop_triggered(4.20, H, rules) is False
    fake = copy.deepcopy(rules)
    fake["exit"]["stop_pct"] = -0.08
    assert ef.stop_line(H, fake) == pytest.approx(4.31 * 0.92, abs=1e-6)
    assert ef.is_stop_triggered(4.09, H, fake) is False


def test_clamp_fill_price_and_idempotency_gate():
    band = {"limit_down": 3.86, "limit_up": 4.72}
    assert ef.clamp_fill_price(3.50, band) == 3.86
    assert ef.clamp_fill_price(5.00, band) == 4.72
    assert ef.clamp_fill_price(4.37, {}) == 4.37
    book = [{"kind": "buy", "date": DAY, "code": "601188"},
            {"kind": "sell", "date": DAY, "code": "601188", "source": "intraday"}]
    assert ef.already_filled_today(book, DAY, "601188") is True
    assert ef.already_filled_today(book, "2026-11-13", "601188") is False
    assert ef.already_filled_today(book, DAY, "600000") is False


def test_rules_pin_intraday_fill(rules):
    cfg = rules["execution"]["intraday_fill"]
    assert cfg["enabled"] is True
    # 2026-12-02：止损改挂单，旧 touch_price_fill_immediately 作废（仅止盈仍触价成交）
    assert cfg["mode"] == "stop_limit_then_fallback"
    assert cfg["stop_limit"]["enabled"] is True
    assert cfg["stop_limit"]["lift_pct"] == pytest.approx(0.005)
    assert cfg["stop_limit"]["fallback_time"] == "14:57"
    assert "exit_plan_preview" in rules["notification"]["events"]
    assert "exit_filled" in rules["notification"]["events"]


# ------------------------------------------------------------------ watcher 集成
def _setup_watcher(monkeypatch, tmp_path, price, rules, *, enabled=True):
    state = {"cash": 64.897, "holding": dict(H)}
    book, sent = [], []
    q = {"price": price, "high": price, "low": price, "prev_close": 4.29,
         "limit_up": 4.72, "limit_down": 3.86, "volume": 1000,
         "quote_time": datetime.now().strftime("%Y%m%d") + "093000"}
    fake_rules = copy.deepcopy(rules)
    fake_rules["execution"]["intraday_fill"]["enabled"] = enabled
    monkeypatch.setattr(pw, "EXIT_PLAN_DIR", tmp_path)
    monkeypatch.setattr(pw, "fetch_quote", lambda code: q)
    monkeypatch.setattr(pw, "load_state", lambda: copy.deepcopy(state))
    monkeypatch.setattr(pw, "save_state", lambda st: state.update(copy.deepcopy(st)))
    monkeypatch.setattr(pw, "append_book", lambda rows: book.extend(rows))
    monkeypatch.setattr(pw.planner, "recent_amplitude", lambda *a, **k: 8.0)
    # 目标价随「当日已走时段」变化；固定在 10:30，否则晚上跑测试会算成收盘档位
    monkeypatch.setattr(pw.planner, "session_elapsed", lambda *a, **k: 0.25)
    monkeypatch.setattr(pw.execution, "sell_watch_started", lambda *a, **k: True)
    monkeypatch.setattr(pw, "quote_is_fresh", lambda *a, **k: True)
    # 2026-12-16：本用例测旧『单点触价止盈/止损挂单』路径，隔离概率区间分时接口
    monkeypatch.setattr(pw.range_pricing, "fetch_minute_series", lambda *a, **k: [])
    monkeypatch.setattr(pw, "today", lambda: DAY)
    monkeypatch.setattr(pw.paper_notify, "emit",
                        lambda event, payload, **kw: sent.append((event, payload)) or True)
    return fake_rules, state, book, sent


def test_stop_places_limit_order_then_fills(monkeypatch, tmp_path, rules):
    """2026-12-02 起止损不再按现价砸：首触只登记挂单，回到挂单价才成交。

    旧断言「触价立刻按 4.05 全清」已作废（用户 2026-12-02 21:11 指出卖在
    恐慌低点），完整流程见 tests/test_paper_stop_limit.py；这里只钉住挂单
    登记后不会立即写账本这一不变式。
    """
    fake, state, book, sent = _setup_watcher(monkeypatch, tmp_path, 4.05, rules)
    # 关掉挂单段，保留旧口径用于本文件其余场景的对照
    fake["execution"]["intraday_fill"]["stop_limit"]["enabled"] = False
    rec = pw.run_sell_round(dict(H), fake, {})
    assert rec["reason"] == "止损" and rec["qty"] == 6600
    assert len(book) == 1 and book[0]["price"] == pytest.approx(4.05)
    assert book[0]["source"] == "intraday"
    assert state["holding"] is None
    assert [e for e, _ in sent] == ["exit_filled"]
    assert sent[0][1]["reason"] == "止损"


def test_ladder_fills_once_and_keeps_preview(monkeypatch, tmp_path, rules):
    fake, state, book, sent = _setup_watcher(monkeypatch, tmp_path, 4.37, rules)
    (tmp_path / f"{DAY}.json").write_text(
        json.dumps({"date": DAY, "preview": {"ceiling": 4.54}}), encoding="utf-8")
    rec = pw.run_sell_round(dict(H), fake, {})
    assert rec["reason"] == "止盈" and rec["qty"] == 1600
    assert len(book) == 1 and state["holding"]["qty"] == 5000
    cur = json.loads((tmp_path / f"{DAY}.json").read_text(encoding="utf-8"))
    assert cur["preview"] == {"ceiling": 4.54}      # 盘前 preview 没被覆盖
    assert len(cur["fills"]) == 1
    assert [e for e, _ in sent] == ["exit_filled"]
    # 同一累计比例再跑一轮：sold_qty 已记，绝不重复卖
    assert pw.run_sell_round(dict(H), fake, {}) is None
    assert len(book) == 1


def test_disabled_switch_never_writes_book(monkeypatch, tmp_path, rules):
    fake, state, book, sent = _setup_watcher(monkeypatch, tmp_path, 4.37, rules,
                                             enabled=False)
    res = pw.run_sell_round(dict(H), fake, {})
    assert res["decision_only"] is True
    assert book == [] and state["holding"]["qty"] == 6600
    assert sent == []
    assert (tmp_path / f"{DAY}.json").exists()       # 旧行为：只写决策


def test_t_plus_1_still_blocks(monkeypatch, tmp_path, rules):
    fake, state, book, sent = _setup_watcher(monkeypatch, tmp_path, 4.05, rules)
    monkeypatch.setattr(pw.execution, "sell_watch_started", lambda *a, **k: False)
    assert pw.run_sell_round(dict(H), fake, {}) is None
    assert book == [] and sent == []


# ------------------------------------------------------------------ 结算幂等
def test_settle_skips_when_intraday_filled(monkeypatch, capsys, rules):
    today = datetime.now().strftime("%Y-%m-%d")
    monkeypatch.setattr(pb, "read_book", lambda: [
        {"kind": "sell", "date": today, "code": "601188", "source": "intraday"}])
    # 持仓要注入，不能依赖真实账本当前恰好有持仓（11-12 冲正后就是空仓，
    # 直接读盘会让这个用例退化成「[结算] 空仓」而测不到幂等分支）。
    monkeypatch.setattr(pb, "load_state", lambda: {"cash": 64.897, "holding": dict(H)})
    monkeypatch.setattr(sys, "argv", ["paper_book.py", "--settle"])
    state_before = (ROOT / "data/paper_book/state.json").read_bytes()
    book_before = (ROOT / "data/paper_book/book.jsonl").read_bytes()
    rc = pb.main()
    assert rc == 0
    assert "幂等跳过" in capsys.readouterr().out
    assert (ROOT / "data/paper_book/state.json").read_bytes() == state_before
    assert (ROOT / "data/paper_book/book.jsonl").read_bytes() == book_before
