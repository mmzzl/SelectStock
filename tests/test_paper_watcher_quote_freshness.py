"""快照日期闸的防漂移测试（2026-11-11 07:35）。

背景（真实事故前兆，不是假想）：2026-11-11 07:30 盘前实测腾讯 qt.gtimg.cn 回吐的是
**上一交易日（11-10）收盘快照**：601188 `quote_time=20261110161448, price=4.61=涨停,
asks=[]`。11-10 是普涨，观察池 10 只里 7 只涨停封板。若 09:15 第一轮不校验日期：
  - `run_round()` 把 601188 判「涨停封板买不进」→ 主循环 `mark_done()` 废掉当日委托单；
  - `run_watch_round()` 推 7 条昨天的假信号，且按天幂等当天锁死、无法纠正。

钉住四件事：
  1. 口径只在 `config/paper_book_rules.json` 的 `watch_scope.quote_freshness` 写一份；
  2. 注入假 field / 假 enabled，代码跟着变（没藏第二份默认值）；
  3. 昨收快照整轮跳过：不推信号、不废单、不算取价失败；当日快照正常放行；
  4. 把闸门关掉（模拟旧代码）确实会复现「废单」，证明这道闸不是多余的。
"""
from __future__ import annotations

import copy
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import paper_book as pb                 # noqa: E402
from scripts import paper_notify as pn               # noqa: E402
from scripts import paper_watcher as pw              # noqa: E402


@pytest.fixture(scope="module")
def rules():
    return pb.active_rules()


# 用相对日期，测试在任何一天都能跑；真源 why 里另钉住实机读数 20261110161448
DAY = datetime.now().strftime("%Y-%m-%d")
PREV_DAY = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
TODAY_STAMP = datetime.now().strftime("%Y%m%d") + "093000"
YESTERDAY_STAMP = (datetime.now() - timedelta(days=1)).strftime("%Y%m%d") + "161448"


def _quote(price=4.61, stamp=YESTERDAY_STAMP, **kw):
    return {"code": "601188", "price": price, "limit_up": 4.61,
            "asks": [], "quote_time": stamp, **kw}


# ------------------------------------------------------------------ 真源唯一性
def test_truth_source_pins_quote_freshness(rules):
    cfg = rules["watch_scope"]["quote_freshness"]
    assert cfg["enabled"] is True
    assert cfg["field"] == "quote_time"
    assert cfg["format"] == "YYYYMMDDHHMMSS"
    assert cfg["require_same_day"] is True
    assert cfg["on_stale"] == "skip_round"
    assert "20261110161448" in cfg["why"]          # 实机证据钉在真源里

    assert any("SUPERSEDED" in s["status"] and "quote_time" in str(s)
               for s in rules["supersedes"])
    assert any("quote_is_fresh" in x for x in rules["do_not_regress_from"])
    blob = "\n".join(rules["sync_checklist"])
    assert "tests/test_paper_watcher_quote_freshness.py" in blob
    assert "scripts/paper_watcher.py" in blob


# ------------------------------------------------------------------ 纯函数
def test_quote_is_fresh_only_accepts_same_day(rules):
    assert pw.quote_is_fresh(_quote(stamp=TODAY_STAMP), day=DAY, rules=rules) is True
    assert pw.quote_is_fresh(_quote(stamp=YESTERDAY_STAMP), day=DAY, rules=rules) is False
    assert pw.quote_is_fresh({"price": 4.61}, day=DAY, rules=rules) is False
    assert pw.quote_is_fresh(None, day=DAY, rules=rules) is False
    assert pw.quote_is_fresh(_quote(stamp=""), day=DAY, rules=rules) is False
    # 换一天：同一张快照在它自己的日期应当放行
    assert pw.quote_is_fresh(_quote(stamp=YESTERDAY_STAMP),
                             day=PREV_DAY, rules=rules) is True


def test_injected_fake_field_and_switch_follow_rules(rules):
    """防漂移核心：改真源里的字段/开关，代码必须跟着变，不许有第二份默认值。"""
    # 用相对日期：写死 20261111 会让这条防漂移测试在 11-12 之后天天假失败
    q = {"price": 4.61, "quote_time": YESTERDAY_STAMP,
         "trade_day": datetime.now().strftime("%Y%m%d")}
    altered = copy.deepcopy(rules)
    altered["watch_scope"]["quote_freshness"]["field"] = "trade_day"
    assert pw.quote_is_fresh(q, day=DAY, rules=altered) is True
    assert pw.quote_is_fresh(q, day=DAY, rules=rules) is False

    off = copy.deepcopy(rules)
    off["watch_scope"]["quote_freshness"]["enabled"] = False
    assert pw.quote_is_fresh(_quote(stamp=YESTERDAY_STAMP), day=DAY, rules=off) is True


# ------------------------------------------------------------------ 观察池三态
def _watch_order():
    return {"code": "601199", "name": "委托票", "watch_list": [
        {"code": "600000", "name": "观察票A", "rank": 2,
         "limit_price": 9.80, "buy_dip": -0.02},
        {"code": "601189", "name": "观察票B", "rank": 3,
         "limit_price": 10.78, "buy_dip": -0.02},
    ]}


def test_stale_batch_skips_whole_round_no_fake_signals(monkeypatch, rules):
    """昨收涨停封板快照：整轮跳过，一条假信号都不能推，账本一字不动。"""
    stale = {
        "601199": _quote(stamp=YESTERDAY_STAMP),
        "600000": {"price": 10.53, "limit_up": 10.53, "asks": [],
                   "quote_time": YESTERDAY_STAMP},
        "601189": {"price": 12.0, "limit_up": 11.0, "asks": [],
                   "quote_time": YESTERDAY_STAMP},
    }
    monkeypatch.setattr("stock_selector.quote.tencent.fetch", lambda codes: stale)
    sent = []
    monkeypatch.setattr(pn, "emit", lambda ev, payload, **kw: sent.append(ev) or True)
    st = {"cash": 28525.12, "holding": None}
    before = copy.deepcopy(st)

    assert pw.run_watch_round(_watch_order(), st, rules) == pw.QUOTE_STALE
    assert sent == []
    assert st == before


def test_fresh_batch_runs_normally(monkeypatch, rules):
    fresh = {
        "601199": _quote(stamp=TODAY_STAMP),
        "600000": {"price": 9.70, "limit_up": 11.0, "asks": [],
                   "quote_time": TODAY_STAMP},          # 回落到低吸价
        "601189": {"price": 12.0, "limit_up": 11.0, "asks": [],
                   "quote_time": TODAY_STAMP},          # 涨停封板
    }
    monkeypatch.setattr("stock_selector.quote.tencent.fetch", lambda codes: fresh)
    sent = []
    monkeypatch.setattr(pn, "emit", lambda ev, payload, **kw: sent.append(ev) or True)

    assert pw.run_watch_round(_watch_order(), {"cash": 1.0, "holding": None},
                              rules) == pw.QUOTE_READY
    assert sent.count("watch_signal") == 2


def test_partially_fresh_batch_filters_stale_codes(monkeypatch, rules):
    """停牌票回吐昨收：不能被当成今天的涨停/低吸信号。"""
    mixed = {
        "601199": _quote(stamp=TODAY_STAMP),
        "600000": {"price": 9.70, "limit_up": 11.0, "asks": [],
                   "quote_time": TODAY_STAMP},
        "601189": {"price": 12.0, "limit_up": 11.0, "asks": [],
                   "quote_time": YESTERDAY_STAMP},      # 停牌 / 旧快照
    }
    monkeypatch.setattr("stock_selector.quote.tencent.fetch", lambda codes: mixed)
    sent = []
    monkeypatch.setattr(pn, "emit",
                        lambda ev, payload, **kw: sent.append((ev, payload)) or True)

    assert pw.run_watch_round(_watch_order(), {"cash": 1.0, "holding": None},
                              rules) == pw.QUOTE_READY
    watch = [p for ev, p in sent if ev == "watch_signal"]
    assert [p["code"] for p in watch] == ["600000"]


def test_quote_failure_is_distinct_from_stale(monkeypatch, rules):
    def boom(codes):
        raise OSError("Temporary failure in name resolution")
    monkeypatch.setattr("stock_selector.quote.tencent.fetch", boom)
    assert pw.run_watch_round(_watch_order(), {}, rules) == pw.QUOTE_FAILED


# ------------------------------------------------------------------ 买入不废单
def test_stale_sealed_quote_never_gives_up_the_order(monkeypatch, rules):
    """最关键的一条：昨收涨停快照不能让当日委托单被 give_up。"""
    monkeypatch.setattr("stock_selector.quote.tencent.fetch",
                        lambda codes: {"601188": _quote(stamp=YESTERDAY_STAMP)})
    marked = []
    monkeypatch.setattr(pw, "mark_done", lambda peak: marked.append(peak))

    order = {"code": "601188", "name": "龙江交通", "signal_day": "2026-11-10",
             "prev_close": 4.61, "limit_price": 4.52}
    st = {"cash": 28525.12, "holding": None}
    peak: dict = {}
    assert pw.run_round(order, st, peak) == "notradable"
    assert peak == {} and marked == []
    assert st == {"cash": 28525.12, "holding": None}


def test_removing_the_gate_reproduces_the_bug(monkeypatch, rules):
    """把闸门关掉（等价于 07:35 之前的旧代码）→ 立刻误判 give_up，证明闸必需。"""
    monkeypatch.setattr("stock_selector.quote.tencent.fetch",
                        lambda codes: {"601188": _quote(stamp=YESTERDAY_STAMP,
                                                        volume=100000)})
    monkeypatch.setattr(pw, "quote_is_fresh", lambda q, **kw: True)
    order = {"code": "601188", "name": "龙江交通", "signal_day": "2026-11-10",
             "prev_close": 4.61, "limit_price": 4.52}
    peak: dict = {}
    assert pw.run_round(order, {"cash": 28525.12, "holding": None}, peak) == "give_up"
    assert peak["note"].startswith("涨停封板")


def test_fresh_quote_still_allows_a_real_fill(monkeypatch, rules):
    """闸门不能挡住正常成交：当日快照回落到低吸价仍要买入（落账全部隔离）。"""
    monkeypatch.setattr("stock_selector.quote.tencent.fetch",
                        lambda codes: {"601188": _quote(price=4.50, stamp=TODAY_STAMP,
                                                        high=4.61, low=4.48,
                                                        volume=100000, limit_down=4.15)})
    written = []
    monkeypatch.setattr(pw, "append_book", lambda rows: written.append(("book", rows)))
    monkeypatch.setattr(pw, "save_state", lambda st: written.append(("state", st)))
    order = {"code": "601188", "name": "龙江交通", "signal_day": "2026-11-10",
             "prev_close": 4.61, "limit_price": 4.52}
    st = {"cash": 28525.12, "holding": None}
    peak: dict = {}
    assert pw.run_round(order, st, peak) == "filled"
    assert peak["fill_price"] == 4.50
    assert len(written) == 2
