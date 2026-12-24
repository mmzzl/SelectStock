"""集合竞价撮合 / T+1 / 账本回填的防漂移测试（2026-11-12 05:10）。

真实事故：2026-11-11 09:15:13，watcher 把集合竞价过程中的瞬时虚拟撮合价 4.15
（当日跌停价、可撤单试单）当成 601188 的成交价写进账本，而当日真实开盘 4.31、
最低 4.20、收 4.29，4.15 从未成交。用户指出「9:15 本身也可以挂单，如果出价比较高，
会按开盘价成交」：9:15 挂单合法，9:25 统一撮合按开盘价成交。

钉住五件事：
  1. 口径只在 config/paper_book_rules.json 的 execution 段写一份；
  2. 注入假规则（时段 / 取价字段 / 成交量开关 / T+1 开关），代码跟着变；
  3. 9:15 虚拟价不成交；9:25 后按开盘价 4.31 成交；开盘价高于限价则委托继续有效；
  4. 买入当日不盯减仓（A 股 T+1）；
  5. 11-11 账本 / 复盘 / 出场计划已按 4.31 回填且与 buy() 重算一致。
"""
from __future__ import annotations

import copy
import json
import sys
from datetime import time as dtime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import paper_book as pb                  # noqa: E402
from scripts import paper_execution as ex             # noqa: E402
from scripts import paper_watcher as pw               # noqa: E402


@pytest.fixture(scope="module")
def rules():
    return pb.active_rules()


def _order():
    return {"code": "601188", "name": "龙江交通", "signal_day": "2026-11-10",
            "prev_close": 4.61, "limit_price": 4.52}


def _quote(**kw):
    q = {"code": "601188", "price": 4.31, "open": 4.31, "high": 4.61, "low": 4.20,
         "prev_close": 4.61, "limit_up": 5.07, "limit_down": 4.15,
         "volume": 3370769, "asks": [(4.32, 100)], "quote_time": "20261111093000"}
    q.update(kw)
    return q


def _isolate(monkeypatch, q):
    """取价与落账全部隔离，测试不碰真实账本。"""
    monkeypatch.setattr(pw, "fetch_quote", lambda code: q)
    written = []
    monkeypatch.setattr(pw, "append_book", lambda rows: written.append(("book", rows)))
    monkeypatch.setattr(pw, "save_state", lambda st: written.append(("state", st)))
    return written


# ------------------------------------------------------------------ 真源唯一性
def test_truth_source_pins_execution(rules):
    e = rules["execution"]
    assert e["auction"]["place_order_from"] == "09:15"
    assert e["auction"]["no_fill_before"] == "09:25"
    assert e["auction"]["matched_price"] == "open"
    assert e["quote_validity"]["require_volume_gt_zero"] is True
    assert e["t_plus_1"]["no_sell_on_buy_day"] is True
    assert rules["version"] == "2026-11-12"
    assert any("SUPERSEDED" in s["status"] and "09:15" in str(s)
               for s in rules["supersedes"])
    assert any("09:30 才判成交" in x for x in rules["do_not_regress_from"])
    blob = "\n".join(rules["sync_checklist"])
    assert "scripts/paper_execution.py" in blob
    assert "tests/test_paper_book_auction_fill.py" in blob
    assert any("2026-11-12" in c["date"] for c in rules["changelog"])


def test_injected_fake_rules_follow(rules):
    """防漂移核心：改真源里的时段 / 取价字段 / 开关，代码行为必须跟着变。"""
    q = _quote()
    later = copy.deepcopy(rules)
    later["execution"]["auction"]["no_fill_before"] = "10:00"
    assert ex.quote_is_tradable(q, later, at=dtime(9, 30))[0] == "auction_pending"
    assert ex.quote_is_tradable(q, rules, at=dtime(9, 30))[0] == "ready"

    no_volume_gate = copy.deepcopy(rules)
    no_volume_gate["execution"]["quote_validity"]["require_volume_gt_zero"] = False
    q0 = _quote(volume=0)
    assert ex.quote_is_tradable(q0, rules, at=dtime(9, 30))[0] == "invalid"
    assert ex.quote_is_tradable(q0, no_volume_gate, at=dtime(9, 30))[0] == "ready"

    price_matched = copy.deepcopy(rules)
    price_matched["execution"]["auction"]["matched_price"] = "price"
    q2 = _quote(open=4.31, price=4.50)
    assert ex.resolve_fill_price(q2, _order(), rules) == 4.31     # 现行：开盘价优先
    assert ex.resolve_fill_price(q2, _order(), price_matched) == 4.50

    t1_off = copy.deepcopy(rules)
    t1_off["execution"]["t_plus_1"]["no_sell_on_buy_day"] = False
    h = {"buy_date": "2026-11-11"}
    assert ex.sell_watch_started(h, rules, day="2026-11-11") is False
    assert ex.sell_watch_started(h, t1_off, day="2026-11-11") is True


# ------------------------------------------------------------------ 集合竞价
def test_0915_virtual_price_never_fills(monkeypatch, rules):
    """09:15:13 的 4.15（跌停试单虚拟价）只能挂单，不能记账。"""
    q = _quote(price=4.15, open=0.0, volume=0, low=4.15, high=4.15, asks=[])
    written = _isolate(monkeypatch, q)
    st = {"cash": 28525.12, "holding": None}
    peak = {}
    assert pw.run_round(_order(), st, peak, rules=rules, at=dtime(9, 15, 13)) == "wait"
    assert st["holding"] is None and written == []
    assert "委托已登记" in peak["note"]


def test_disabling_auction_gate_reproduces_phantom_fill(monkeypatch, rules):
    """把闸关掉（等价于旧代码）→ 4.15 立刻变幽灵成交，证明这道闸不是多余的。"""
    off = copy.deepcopy(rules)
    off["execution"]["auction"]["no_fill_before"] = "09:15"
    off["execution"]["quote_validity"]["require_volume_gt_zero"] = False
    q = _quote(price=4.15, open=0.0, volume=0, low=4.15, high=4.15, asks=[])
    _isolate(monkeypatch, q)
    peak = {}
    assert pw.run_round(_order(), {"cash": 28525.12, "holding": None}, peak,
                        rules=off, at=dtime(9, 15, 13)) == "filled"
    assert peak["fill_price"] == 4.15


def test_open_auction_fills_at_open_price(monkeypatch, rules):
    """挂 4.52、开盘 4.31 ⇒ 9:25 按开盘价成交，股数/费用/含费成本全部重算。"""
    written = _isolate(monkeypatch, _quote())
    st = {"cash": 28525.12, "holding": None}
    peak = {}
    assert pw.run_round(_order(), st, peak, rules=rules, at=dtime(9, 30)) == "filled"
    assert peak["fill_price"] == 4.31
    assert peak["fill_qty"] == 6600
    assert st["holding"]["entry"] == 4.31
    assert st["holding"]["cost_basis"] == 4.3122
    assert "开盘价" in peak["note"]
    assert len(written) == 2


def test_invalid_quotes_never_fill(monkeypatch, rules):
    """无成交量 / 低于跌停 / 现价脱离当日高低区间：都只能等，不写账本。"""
    for bad in (_quote(volume=0),
                _quote(price=4.10, low=4.10),
                _quote(price=4.80, low=4.20, high=4.61)):
        written = _isolate(monkeypatch, bad)
        st = {"cash": 28525.12, "holding": None}
        assert pw.run_round(_order(), st, {}, rules=rules, at=dtime(9, 30)) == "notradable"
        assert st["holding"] is None and written == []


def test_open_above_limit_keeps_order_alive(monkeypatch, rules):
    """开盘价高于限价：委托不成交但继续有效，盘中回落到限价才成交。"""
    q_high = _quote(open=4.60, price=4.60, low=4.55, high=4.61,
                    asks=[(4.60, 100)])
    written = _isolate(monkeypatch, q_high)
    assert pw.run_round(_order(), {"cash": 28525.12, "holding": None}, {},
                        rules=rules, at=dtime(9, 30)) == "wait"
    assert written == []

    q_dip = _quote(open=4.60, price=4.50, low=4.45, high=4.61,
                   asks=[(4.51, 100)])
    written = _isolate(monkeypatch, q_dip)
    peak = {}
    assert pw.run_round(_order(), {"cash": 28525.12, "holding": None}, peak,
                        rules=rules, at=dtime(10, 5)) == "filled"
    assert peak["fill_price"] == 4.50


def test_limit_up_sealed_gives_up(monkeypatch, rules):
    """涨停封板买不进 → 记错过，不追高、不虚构成交。"""
    q = _quote(price=5.07, open=5.07, low=5.07, high=5.07, asks=[])
    written = _isolate(monkeypatch, q)
    peak = {}
    assert pw.run_round(_order(), {"cash": 28525.12, "holding": None}, peak,
                        rules=rules, at=dtime(9, 30)) == "give_up"
    assert peak["note"].startswith("涨停封板") and written == []


# ------------------------------------------------------------------ T+1
def test_t_plus_1_blocks_sell_watch_on_buy_day(monkeypatch, rules):
    h = {"code": "601188", "buy_date": "2026-11-11", "qty": 6600,
         "orig_qty": 6600, "sold_qty": 0, "cost_basis": 4.3122}
    assert ex.sell_watch_started(h, rules, day="2026-11-11") is False
    assert ex.sell_watch_started(h, rules, day="2026-11-12") is True

    monkeypatch.setattr(pw, "today", lambda: "2026-11-11")
    monkeypatch.setattr(pw, "fetch_quote",
                        lambda code: pytest.fail("买入当日不该取价算减仓"))
    assert pw.run_sell_round(h, rules, {}) is None


# ------------------------------------------------------------------ 账本回填
def test_2026_11_11_book_matches_recomputed_fill():
    book = ROOT / "data/paper_book/book.jsonl"
    rows = [json.loads(x) for x in book.read_text(encoding="utf-8").splitlines() if x.strip()]
    hits = [r for r in rows if r.get("kind") == "buy" and r.get("date") == "2026-11-11"
            and r.get("code") == "601188"]
    assert len(hits) == 1
    rec = hits[0]
    assert rec["price"] == 4.31 and rec["qty"] == 6600
    assert rec["fee"] == 14.22 and rec["cost_basis"] == 4.3122
    assert "开盘价" in rec["note"]

    st = {"cash": 28525.12, "holding": None}
    again = pw.buy(st, "601188", "龙江交通", "2026-11-10", 4.31, "recompute")
    assert again["qty"] == rec["qty"] and again["cost_basis"] == rec["cost_basis"]

    # 2026-11-12 23:20 起：这里改成「本轮账（2026-11-06 起，本金 2.5 万）重放 == state.cash」。
    # 原来断言的是「state.cash == 只买入这一笔之后的现金」，它隐含「之后没有别的流水」，
    # 11-12 回填四档止盈后必然失败；而重放不变量任何时点都成立，也能抓住账本与 state 脱节。
    # 只重放 11-06 之后：更早的是 -8% 时代的回填流水，口径不同、也不属于本轮本金。
    START_DAY, CAPITAL = "2026-11-06", 25000.0
    cash = CAPITAL
    # 2026-11-25：按代码跟踪持仓成本，不再假设「最近一笔 buy 就是本次卖出的成本」。
    # 11-19/20 事故回填的 001389 止损 sell 追加在文件末尾，中间隔着 601133 / 600360
    # 的买卖；用全局 holding_cb 会把 82.1511 错配成 8.6643，重放必然对不上 state。
    pos: dict[str, dict] = {}
    for r in rows:
        if r.get("voided") or str(r.get("date") or "") < START_DAY:
            continue
        if r.get("kind") == "buy":
            cash -= r["qty"] * r["price"] + float(r.get("fee") or 0.0)
            pos[r["code"]] = {"cb": float(r["cost_basis"]),
                              "buy_date": r.get("date"), "qty": int(r["qty"])}
        elif r.get("kind") == "sell":
            # 卖出净额 = realized + 卖出股数 × 当时持仓成本（sell 流水不落 cost_basis，
            # 从该代码的 buy 记下来），避免在测试里复算费率与费用四舍五入
            cb = pos.get(r["code"], {}).get("cb", 0.0)
            cash += float(r["realized"]) + r["qty"] * cb
            info = pos.get(r["code"])
            # 老流水（11-09 及之前）没有 remaining_qty：卖满买入股数就是全清
            if (r.get("remaining_qty") == 0 or
                    (r.get("remaining_qty") is None and info
                     and int(r["qty"]) >= int(info["qty"]))):
                pos.pop(r["code"], None)
    state = json.loads((ROOT / "data/paper_book/state.json").read_text(encoding="utf-8"))
    assert abs(state["cash"] - cash) < 0.05
    if not pos:
        assert state["holding"] is None
    else:
        code, info = next(iter(pos.items()))
        assert state["holding"]["code"] == code
        assert state["holding"]["buy_date"] == info["buy_date"]


def test_2026_11_11_replay_and_exit_plan_were_corrected():
    it = json.loads((ROOT / "data/paper_book/intraday/2026-11-11.json")
                    .read_text(encoding="utf-8"))
    assert it["filled"] is True and it["fill_price"] == 4.31
    assert it["fill_qty"] == 6600 and it["low"] == 4.20 and it["open"] == 4.31
    ep = json.loads((ROOT / "data/paper_book/exit_plans/2026-11-11.json")
                    .read_text(encoding="utf-8"))
    assert ep["exit_plan"] is None and "T+1" in ep["note"]
