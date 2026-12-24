"""影子账号「盯盘范围 + 交易策略推送」的防漂移测试。

用户 2026-11-10 22:40 / 22:45 / 23:01 三次口径：
  只用影子账号盯盘； observation 可以多盯几个（榜单前 N 只）；持仓票也一起盯；
  有交易策略就推一份到钉钉。主盯盘 4 个常驻进程停用。

钉住四件事：
  1. 规则真源的 watch_scope / notification 段（含「下单范围不变」）；
  2. 注入假规则，渠道 / 事件开关 / 观察票定价都跟着变 —— 证明没藏第二份口径；
  3. 推送按天幂等、失败不抛、失败不写状态；
  4. 观察池一轮**只推不买**，绝不写账本（单票串行规则不能被「多盯几个」带偏）。
"""
from __future__ import annotations

import copy
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import paper_book as pb                 # noqa: E402
from scripts import paper_notify as pn               # noqa: E402
from scripts import paper_order_pricing as pop       # noqa: E402


@pytest.fixture(scope="module")
def rules():
    return pb.active_rules()


# 2026-11-11 起观察池有快照日期闸：假行情必须带当日 quote_time 才会被判定
TODAY_STAMP = datetime.now().strftime("%Y%m%d") + "093000"

ALL_EVENTS = {
    "order_created", "buy_filled", "buy_give_up", "order_cancelled",
    "exit_plan", "settled", "watcher_unhealthy", "watch_signal", "holding_status",
    "fill_correction", "exit_plan_preview", "exit_filled",
    # 2026-11-28 新增：卖出后接续买入的盘前预案 + 账本一致性告警
    "entry_plan_preview", "book_drift_alert",
}


# ------------------------------------------------------------------ 规则真源
def test_rules_pin_watch_scope(rules):
    ws = rules["watch_scope"]
    assert ws["full_market"] is False
    assert ws["buy_rule_unchanged"] is True
    assert ws["include_holding"] is True
    assert ws["observe_top_n"] == 10
    assert ws["max_codes_per_round"] >= ws["observe_top_n"] + 2
    assert len(ws["disabled_programs"]) == 4
    assert "selectstock-scheduler" in " ".join(ws["must_keep"])
    # 扩大观察范围没有把单票串行的下单规则一起改掉
    assert rules["account"]["max_positions"] == 1
    assert rules["account"]["buy_only_when_flat"] is True


def test_rules_pin_notification(rules):
    n = rules["notification"]
    assert n["enabled"] is True
    assert n["channel"] == "dingtalk"
    assert n["channel_key"] == "ding_ops"
    assert n["dedupe"]["only_write_on_success"] is True
    assert set(n["events"]) == ALL_EVENTS
    assert all(n["events"].values())
    assert "notify_service" in n["not_notify_service"]
    assert n["health"]["max_consecutive_quote_failures"] == 12


def test_rules_mark_main_watcher_as_superseded(rules):
    blob = " ".join(str(s) for s in rules["supersedes"])
    assert "主盯盘" in blob and "SUPERSEDED" in blob
    dont = "\n".join(rules["do_not_regress_from"])
    assert "alert_pusher" in dont and "notify_service.emit" in dont
    assert "autostart=true" in dont


def test_sync_checklist_covers_new_places(rules):
    blob = "\n".join(rules["sync_checklist"])
    for path in ("scripts/paper_notify.py", "scripts/nextday_order.py",
                 "scripts/paper_watcher.py", "scripts/paper_book.py",
                 "tests/test_paper_notify.py", "config/inputs.conf", "deploy/selectstock-"):
        assert path in blob, path


# ------------------------------------------------------------------ 单一真源
def test_emit_uses_channel_from_injected_rules(tmp_path, rules):
    """注入假规则，渠道必须跟着变 —— 代码里不能藏一份 dingtalk/ding_ops。"""
    fake = copy.deepcopy(rules)
    fake["notification"]["channel"] = "wecom"
    fake["notification"]["channel_key"] = "wecom_ops"
    seen = []
    ok = pn.emit("order_created", pn.SAMPLE["order_created"], rules=fake,
                 day="2026-11-11", state_dir=tmp_path,
                 send_fn=lambda ch, key, title, text: seen.append((ch, key, title, text)) or True)
    assert ok is True
    assert seen[0][0] == "wecom" and seen[0][1] == "wecom_ops"


def test_disabled_event_and_disabled_global_do_not_send(tmp_path, rules):
    seen = []
    send = lambda *a: seen.append(a) or True
    fake = copy.deepcopy(rules)
    fake["notification"]["events"]["buy_filled"] = False
    assert pn.emit("buy_filled", {}, rules=fake, day="2026-11-11",
                   state_dir=tmp_path, send_fn=send) is False
    fake2 = copy.deepcopy(rules)
    fake2["notification"]["enabled"] = False
    assert pn.emit("order_created", {}, rules=fake2, day="2026-11-11",
                   state_dir=tmp_path, send_fn=send) is False
    assert not seen


def test_observe_limit_price_follows_rules_buy_dip(rules):
    """观察票与委托单共用 buy_dip / 基准硬闸，不许另写一份 ×0.98。"""
    assert pop.observe_limit_price(10.0, rules)["limit_price"] == 9.80
    fake = copy.deepcopy(rules)
    fake["entry"]["buy_dip"] = -0.03
    assert pop.observe_limit_price(10.0, fake)["limit_price"] == 9.70
    order = pop.compute_pricing(10.0, 9.50, 28525.12, rules)
    assert order["limit_price"] == pop.observe_limit_price(10.0, rules)["limit_price"]
    assert pop.observe_limit_price(4.61, rules)["limit_price"] == 4.52   # 601188 真实案例


# ------------------------------------------------------------------ 幂等 / 失败
def test_emit_is_idempotent_and_ladder_upgrade_is_a_new_message(tmp_path, rules):
    seen = []
    send = lambda *a: seen.append(a) or True
    kw = dict(rules=rules, day="2026-11-11", state_dir=tmp_path, send_fn=send)
    assert pn.emit("exit_plan", pn.SAMPLE["exit_plan"], dedupe_key="601188:0.75", **kw) is True
    assert pn.emit("exit_plan", pn.SAMPLE["exit_plan"], dedupe_key="601188:0.75", **kw) is False
    assert pn.emit("exit_plan", pn.SAMPLE["exit_plan"], dedupe_key="601188:1.00", **kw) is True
    assert len(seen) == 2
    state = (tmp_path / "2026-11-11.json").read_text(encoding="utf-8")
    assert "exit_plan:601188:0.75" in state and "exit_plan:601188:1.00" in state


def test_failed_send_is_not_recorded_and_does_not_raise(tmp_path, rules):
    calls = []
    send = lambda *a: calls.append(a) or False
    kw = dict(rules=rules, day="2026-11-11", state_dir=tmp_path, send_fn=send,
              dedupe_key="601188")
    assert pn.emit("buy_filled", {}, **kw) is False
    # 失败不写幂等状态，下一轮可以重试
    assert not (tmp_path / "2026-11-11.json").exists()
    assert pn.emit("buy_filled", {}, **kw) is False
    assert len(calls) == 2


def test_send_exception_is_swallowed(tmp_path, rules):
    def boom(*a):
        raise RuntimeError("webhook down")
    assert pn.emit("settled", {}, rules=rules, day="2026-11-11",
                   state_dir=tmp_path, send_fn=boom) is False


# ------------------------------------------------------------------ 渲染
def test_render_all_events_have_title_footer_and_key_numbers(rules):
    for event, payload in pn.SAMPLE.items():
        title, text = pn.render(event, payload)
        assert title.startswith("[影子盘]"), event
        assert "config/paper_book_rules.json" in text, event
        assert len(text) > 40, event
    assert "4.52" in pn.render("order_created", pn.SAMPLE["order_created"])[1]
    assert "1500" in pn.render("exit_plan", pn.SAMPLE["exit_plan"])[1]
    assert "保本价" in pn.render("holding_status", pn.SAMPLE["holding_status"])[1]
    assert "只作观察" in pn.render("watch_signal", pn.SAMPLE["watch_signal"])[1]


def test_unknown_event_is_rejected():
    with pytest.raises(ValueError, match="未知推送事件"):
        pn.render("no_such_event", {})


def test_fill_correction_renders_old_new_and_not_a_new_trade(rules):
    """2026-11-11 601188 幽灵成交更正：旧值/新值都在，且明确不是当日新买入。"""
    title, text = pn.render("fill_correction", {
        "code": "601188", "name": "龙江交通", "day": "2026-11-11",
        "old_price": 4.15, "old_qty": 6800, "old_cost_basis": 4.1521, "old_cash": 291.01,
        "price": 4.31, "qty": 6600, "fee": 14.22, "cost_basis": 4.3122, "cash": 64.897,
        "reason": "09:15:13 集合竞价瞬时虚拟价被当成成交价，9:25 实际按开盘价成交",
        "corrected_files": "book.jsonl / state.json", "backup": "backup_20261112_0510/",
    })
    assert "成交更正" in title
    assert "非当日新成交" in text
    assert "4.15" in text and "6800" in text                       # 旧值（作废）
    assert "4.31" in text and "6600" in text and "4.3122" in text   # 新值
    assert "请以更正后数据为准" in text
    assert "config/paper_book_rules.json" in text


def test_fill_correction_switch_follows_injected_rules(tmp_path, rules):
    """防漂移：真源关掉该事件，emit 必须不发；打开则只发一条（按天幂等）。"""
    seen = []
    send = lambda *a: seen.append(a) or True
    payload = pn.SAMPLE["fill_correction"]
    fake = copy.deepcopy(rules)
    fake["notification"]["events"]["fill_correction"] = False
    assert pn.emit("fill_correction", payload, rules=fake, day="2026-11-12",
                   state_dir=tmp_path, send_fn=send) is False
    assert not seen
    assert pn.emit("fill_correction", payload, rules=rules, day="2026-11-12",
                   state_dir=tmp_path, send_fn=send) is True
    assert pn.emit("fill_correction", payload, rules=rules, day="2026-11-12",
                   state_dir=tmp_path, send_fn=send) is False
    assert len(seen) == 1


# ------------------------------------------------------------------ 多盯但不下单
def test_watch_round_only_observes_never_trades(tmp_path, monkeypatch, rules):
    """榜单观察票 + 持仓票一起盯，但一轮下来账本一个字段都不能变。"""
    import scripts.paper_watcher as pw

    quotes = {
        "600000": {"price": 9.70, "limit_up": 11.0, "asks": [],     # 已回落到低吸价 9.80
                   "quote_time": TODAY_STAMP},
        "601188": {"price": 4.90, "limit_up": 5.07, "asks": [],     # 持仓票
                   "quote_time": TODAY_STAMP},
        "601189": {"price": 12.0, "limit_up": 11.0, "asks": [],     # 涨停封板观察票
                   "quote_time": TODAY_STAMP},
    }
    monkeypatch.setattr("stock_selector.quote.tencent.fetch", lambda codes: quotes)
    sent = []
    monkeypatch.setattr(pn, "emit", lambda ev, payload, **kw: sent.append((ev, payload)) or True)

    st = {"holding": {"code": "601188", "name": "持仓票", "qty": 6300,
                      "entry": 4.52, "cost_basis": 4.5223, "buy_date": "2026-11-09"},
          "cash": 34.60}
    before = copy.deepcopy(st)
    order = {"code": "601199", "name": "委托票", "watch_list": [
        {"code": "600000", "name": "观察票A", "rank": 2,
         "limit_price": 9.80, "buy_dip": -0.02},
        {"code": "601189", "name": "观察票B", "rank": 3,
         "limit_price": 10.78, "buy_dip": -0.02},
    ]}
    assert pw.run_watch_round(order, st, rules) == pw.QUOTE_READY

    events = [e for e, _ in sent]
    assert "holding_status" in events                       # 持仓也一起盯
    assert events.count("watch_signal") == 2                # 低吸 + 封板各一条
    assert not any(e in ("buy_filled", "settled") for e in events)
    assert st == before                                     # 账本一字未动
    watch_payloads = [p for e, p in sent if e == "watch_signal"]
    assert {p["signal"] for p in watch_payloads} == {"回落到低吸价", "涨停封板买不进"}


def test_watch_round_reports_quote_failure(tmp_path, monkeypatch, rules):
    import scripts.paper_watcher as pw

    def boom(codes):
        raise OSError("Temporary failure in name resolution")
    monkeypatch.setattr("stock_selector.quote.tencent.fetch", boom)
    order = {"code": "601199", "watch_list": [{"code": "600000", "limit_price": 9.8}]}
    assert pw.run_watch_round(order, {}, rules) == pw.QUOTE_FAILED
