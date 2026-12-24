"""卖出成交的行情闸防漂移测试（2026-11-12 23:05）。

真实事故：2026-11-12 09:15:20，watcher 把 601188 的现价判成 3.86 触发「止损」并全清
6600 股，写进账本 realized -3010。而 3.86 正是 4.29×(1-10%) 的**跌停价**，也是 9:15
集合竞价里可撤单的瞬时虚拟撮合价；当日真实区间 low 4.14 / high 4.72 / 收 4.72（涨停），
3.86 全天从未成交。真源 `execution.quote_validity` 早就写明「已过 9:25 + 有成交量 +
现价落在 [low,high] 与 [涨跌停] 内才算成交价」，是 `run_sell_round()` 只过了
`quote_is_fresh()`、没调 `paper_execution.quote_is_tradable()`。

钉住四件事：
  1. 9:15-9:25 集合竞价的瞬时虚拟价一律不落账（返回 auction_pending）；
  2. 现价贴在跌停价 ⇒ 跌停封板卖不出，不虚构卖出；
  3. 过了闸、真跌破止损线才落账，成交价是当轮现价；
  4. 时段/区间开关注入假规则后行为跟着变（不是代码里另写一份常量）。
"""
from __future__ import annotations

import copy
import sys
from datetime import datetime, time as dtime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import paper_book as pb                  # noqa: E402
from scripts import paper_watcher as pw               # noqa: E402


@pytest.fixture(scope="module")
def rules():
    return pb.active_rules()


def _today_stamp(hhmmss: str = "093500") -> str:
    return datetime.now().strftime("%Y%m%d") + hhmmss


def _holding():
    return {"code": "601188", "name": "龙江交通", "qty": 6600, "orig_qty": 6600,
            "sold_qty": 0, "entry": 4.31, "cost_basis": 4.3122,
            "buy_date": "2026-11-11", "signal_day": "2026-11-10"}


def _quote(**kw):
    """11-12 的真实区间：开 4.19 / 低 4.14 / 高 4.72 / 昨收 4.29，跌停 3.86。"""
    q = {"code": "601188", "price": 4.05, "open": 4.19, "high": 4.72, "low": 4.14,
         "prev_close": 4.29, "limit_up": 4.72, "limit_down": 3.86,
         "volume": 3447360, "asks": [(4.06, 100)], "quote_time": _today_stamp()}
    q.update(kw)
    return q


@pytest.fixture
def wired(monkeypatch, tmp_path):
    """把取价 / 读 state / 写盘全换成内存态，只观察决策与落账内容。

    EXIT_PLAN_DIR 也必须指到 tmp_path：真落账分支会往下写 fills，
    指到真实目录就会污染 data/paper_book/exit_plans（2026-11-12 22:58 踩过一次）。
    """
    calls = {"book": [], "saved": []}
    state = {"cash": 25515.42, "start_equity": 25000.0, "holding": _holding()}

    def _load_state():
        return copy.deepcopy(state)

    def _append_book(rows):
        calls["book"].extend(rows)

    def _save_state(st):
        state.clear()
        state.update(copy.deepcopy(st))
        calls["saved"].append(copy.deepcopy(st))

    monkeypatch.setattr(pw, "load_state", _load_state)
    monkeypatch.setattr(pw, "append_book", _append_book)
    monkeypatch.setattr(pw, "save_state", _save_state)
    monkeypatch.setattr(pw, "EXIT_PLAN_DIR", tmp_path)
    return calls


def test_auction_virtual_limit_down_is_not_a_fill(monkeypatch, wired, rules):
    """9:15:20 的 3.86（跌停虚拟价）绝不能落账——这就是 11-12 的事故现场。"""
    q = _quote(price=3.86, low=3.86, high=3.86, volume=0)
    monkeypatch.setattr(pw, "fetch_quote", lambda code: q)

    out = pw.run_sell_round(_holding(), rules, {}, at=dtime(9, 15, 20))

    assert out and out["gate"] == "auction_pending"
    assert wired["book"] == [], "集合竞价虚拟价不得写账本"
    assert wired["saved"] == []


def test_limit_down_sealed_does_not_sell(monkeypatch, wired, rules):
    """贴着跌停价说明买盘被打光：实盘卖不出，账本不许虚构成交。"""
    q = _quote(price=3.86, low=3.86, high=3.90)
    monkeypatch.setattr(pw, "fetch_quote", lambda code: q)

    out = pw.run_sell_round(_holding(), rules, {}, at=dtime(9, 35))

    assert out and out["gate"] == "limit_down_sealed"
    assert wired["book"] == []


def test_price_out_of_low_high_is_rejected(monkeypatch, wired, rules):
    """价格越界（比最高价还高/比最低价还低）的快照不判成交。"""
    q = _quote(price=5.20)
    monkeypatch.setattr(pw, "fetch_quote", lambda code: q)

    out = pw.run_sell_round(_holding(), rules, {}, at=dtime(9, 35))

    assert out and out["gate"] == "invalid"
    assert wired["book"] == []


def test_stop_loss_places_order_after_gate(monkeypatch, wired, rules):
    """过了闸且真跌破止损线才登记挂单；2026-12-02 起不再按现价立刻砸。

    旧断言「触价即按现价 4.05 落账」已作废（用户 2026-12-02 21:11 改口径），
    成交流程见 tests/test_paper_stop_limit.py；这里只钉住行情闸之后走挂单分支。
    """
    monkeypatch.setattr(pw, "fetch_quote", lambda code: _quote(price=4.05, low=4.02))

    out = pw.run_sell_round(_holding(), rules, {}, at=dtime(9, 35))

    assert out["stop_limit_placed"] is True
    assert abs(out["order_price"] - 4.07) < 1e-9   # 4.05 × 1.005 → 4.07
    assert wired["book"] == []                     # 首触不落账，挂单等反弹
    assert wired["saved"], "挂单状态必须存 state"
    assert "gate" not in out


def test_gate_reads_rules_not_hardcoded(monkeypatch, wired, rules):
    """把 no_fill_before 挪到 09:35，09:30 就必须还算集合竞价——注入假规则要生效。"""
    fake = copy.deepcopy(rules)
    fake["execution"]["auction"]["no_fill_before"] = "09:35"
    monkeypatch.setattr(pw, "fetch_quote", lambda code: _quote(price=3.90, low=3.88))

    out = pw.run_sell_round(_holding(), fake, {}, at=dtime(9, 30))

    assert out and out["gate"] == "auction_pending"
    assert wired["book"] == []
