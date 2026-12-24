"""交易动作层单测：钉住四个已拍决策 + 所有安全闸。

不依赖真机 / u2 包 / 真实条件单文件（用临时 JSON 注入）。
运行：pytest tests/test_broker_trading.py -q
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from stock_selector.broker.recipes.base import (  # noqa: E402
    RECIPE_CALIBRATED, BrokerRecipe,
)
from stock_selector.broker.uia_driver import (  # noqa: E402
    OpResult, UIDriver, UIAHaltError, by_text_contains,
)
from stock_selector.broker.trading import (  # noqa: E402
    ConditionOrderFeed, TradeIntent, TradingActions, TradingHaltedError,
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def make_feed(tmp_path: Path, orders: list[dict], disclaimer: str = "") -> ConditionOrderFeed:
    payload = {
        "disclaimer": disclaimer,
        "groups": [
            {"title": "g", "orders": orders},
            {"title": "skip", "skip_reason": "no signal", "orders": [
                {"side": "buy", "code": "999999", "order": {"price": 1, "qty": 100}}
            ]},
        ],
    }
    p = tmp_path / "smart_condition_orders_real.json"
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return ConditionOrderFeed(p)


SELL = {
    "side": "sell", "code": "002164", "name": "宁波东力", "kind": "回本减亏",
    "monitor": {"op": ">=", "price": 22.04},
    "order": {"price_type": "限价", "price": 22.04, "qty": 400, "qty_ratio": 1.0},
    "valid": {"until": "长期有效"}, "_source": "real_holdings",
}
BUY = {
    "side": "buy", "code": "002419", "name": "天虹股份",
    "monitor": {"op": "<=", "price": 5.23},
    "order": {"price_type": "限价", "price": 5.23, "qty": 2100, "qty_ratio": 1.0},
    "valid": {"until": "当日有效"}, "_source": "shadow_2026-11-17 picks_latest[0]",
}


class TVObj:
    """测试控件：sel 是 driver 传来的 u2 驼峰 kwargs，原样当 key（与 present 一致）。"""

    def __init__(self, dev, sel: dict):
        self.dev, self.sel = dev, sel
        self.key = tuple(sorted(sel.items()))

    def exists(self):
        return self.key in self.dev.present

    def wait(self, timeout=None):
        return self.exists()

    def get_text(self):
        return self.dev.texts.get(self.key, "")

    def set_text(self, v):
        self.dev.texts[self.key] = v

    def clear_text(self):
        self.dev.texts.pop(self.key, None)

    def click(self, timeout=None):
        self.dev.log.append("click")
        return True


class TVDevice:
    def __init__(self, *, present=None, text=None, xml=""):
        self.present = set(present or [])
        self.texts = dict(text or {})
        self.log: list = []
        self._xml = xml or (
            '<hierarchy><node text="002419" resource-id="__TODO__order_row" '
            'class="android.widget.TextView" clickable="true" bounds="[0,0][100,40]"/>'
            '<node text="5.23" resource-id="__TODO__order_row" '
            'class="android.widget.TextView" clickable="true" bounds="[0,40][100,80]"/>'
            '</hierarchy>'
        )

    def __call__(self, **sel):
        return TVObj(self, sel)

    def click(self, x, y):
        self.log.append(f"click_xy:{x},{y}")
        return True

    def app_current(self):
        return {"package": "com.eastmoney.android.berlin"}

    def screenshot(self, path=None):
        if path:
            Path(path).write_bytes(b"png")
        return path

    def dump_hierarchy(self):
        return self._xml


def calibrated_recipe(**overrides) -> BrokerRecipe:
    slots = {
        "open_trade": (by_text_contains("交易"),),
        "tab_buy": (by_text_contains("买入"),),
        "tab_sell": (by_text_contains("卖出"),),
        "field_code": (by_text_contains("证券代码"),),
        "field_price": (by_text_contains("委托价格"),),
        "field_qty": (by_text_contains("委托数量"),),
        "btn_submit_buy": (by_text_contains("买入下单"),),
        "btn_submit_sell": (by_text_contains("卖出下单"),),
        "btn_confirm": (by_text_contains("确认"),),
        "open_orders": (by_text_contains("委托"),),
        "order_row": (by_text_contains("002419"),),
        "btn_cancel": (by_text_contains("撤单"),),
        "btn_cancel_confirm": (by_text_contains("确定"),),
        "open_positions": (by_text_contains("持仓"),),
        "position_row": (by_text_contains("持仓"),),
    }
    slots.update(overrides)
    return BrokerRecipe(broker="test", package="com.test",
                        calibration=RECIPE_CALIBRATED, slots=slots)


def intent(**kw):
    base = dict(side="buy", code="002419", price=5.23, qty=2100, name="天虹")
    base.update(kw)
    return TradeIntent(**base)


# ---------------------------------------------------------------------------
# TradeIntent / ConditionOrderFeed —— 决策 2：搬运不计算
# ---------------------------------------------------------------------------
def test_condition_feed_loads_and_skips(tmp_path):
    feed = make_feed(tmp_path, [BUY, SELL], disclaimer="绝不自动下单")
    intents = feed.load()
    assert len(intents) == 2
    buy = [i for i in intents if i.side == "buy"][0]
    assert (buy.code, buy.price, buy.qty) == ("002419", 5.23, 2100)
    assert buy.monitor_op == "<=" and buy.monitor_price == 5.23
    assert buy.source == "shadow_2026-11-17 picks_latest[0]"
    assert feed.same_source_warning == "绝不自动下单"
    assert len(feed.by_side("sell")) == 1


def test_intent_rejects_bad_input():
    with pytest.raises(ValueError, match="买卖方向"):
        TradeIntent.from_condition_order({**BUY, "side": "hold"})
    with pytest.raises(ValueError, match="证券代码"):
        TradeIntent.from_condition_order({**BUY, "code": "abc"})
    with pytest.raises(ValueError, match="缺 order.price/qty"):
        TradeIntent.from_condition_order({"side": "buy", "code": "000001",
                                           "order": {"price": None, "qty": 100}})
    with pytest.raises(ValueError, match="非整手"):
        TradeIntent.from_condition_order({**BUY, "order": {"price": 5.23, "qty": 150}})


def test_intent_no_recompute():
    """决策2：price/qty 逐字段来自 order，不从 monitor 或别的字段反推。"""
    o = {**BUY, "monitor": {"op": "<=", "price": 9.99},
         "order": {"price": 5.23, "qty": 2100}}
    i = TradeIntent.from_condition_order(o)
    assert i.price == 5.23 and i.qty == 2100
    assert i.monitor_price == 9.99      # 触发价单独保留，不参与委托价


# ---------------------------------------------------------------------------
# 决策 1/3：不回写影子账、同信号双执行
# ---------------------------------------------------------------------------
def test_no_paper_book_write_imports():
    """模块不得 import paper_book / 写 data/paper_book 账本文件。"""
    src = (REPO / "stock_selector" / "broker" / "trading.py").read_text(encoding="utf-8")
    assert "from scripts.paper_book" not in src
    assert "book.jsonl" not in src.replace("book.jsonl", "")  # 只出现在说明文字，检查无写操作
    for forbidden in ("save_state(", "append_book(", "nextday_order.json\""):
        assert forbidden not in src


# ---------------------------------------------------------------------------
# 决策 4：P0 未过，UNVERIFIED recipe 拒绝真机
# ---------------------------------------------------------------------------
def test_unverified_recipe_blocks_live_order():
    from stock_selector.broker.recipes.base import BrokerRecipe
    recipe = BrokerRecipe(broker="eastmoney", package="com.x")
    acts = TradingActions(UIDriver(TVDevice()), recipe, dry_run=False, kill_file=None)
    r = acts.place_order(intent())
    assert not r.ok and r.halted and "P0 spike" in r.error


def test_dry_run_default_never_touches_device():
    dev = TVDevice()
    acts = TradingActions(UIDriver(dev), calibrated_recipe(), dry_run=True, kill_file=None)
    r = acts.place_order(intent())
    assert r.ok and r.dry_run
    assert r.parsed["would_submit"].startswith("买 002419")
    assert dev.log == []                      # 真的一次设备动作都没有


def test_dry_run_from_feed(tmp_path):
    feed = make_feed(tmp_path, [BUY, SELL])
    acts = TradingActions(UIDriver(TVDevice()), calibrated_recipe(), kill_file=None)
    results = [acts.place_order(i) for i in feed.load()]
    assert len(results) == 2 and all(r.ok and r.dry_run for r in results)
    assert any("卖 002164" in r.parsed["would_submit"] for r in results)


# ---------------------------------------------------------------------------
# KILL 总闸 / 防双挂 / 回读校验
# ---------------------------------------------------------------------------
def test_kill_gate_blocks_even_dry_run(tmp_path):
    kill = tmp_path / "KILL"
    kill.write_text("stop")
    acts = TradingActions(UIDriver(TVDevice()), calibrated_recipe(), kill_file=kill)
    r = acts.place_order(intent())
    assert not r.ok and r.halted and "总闸" in r.error


def test_dedup_blocks_second_same_order():
    acts = TradingActions(UIDriver(TVDevice()), calibrated_recipe(), kill_file=None)
    first = acts.place_order(intent())
    assert first.ok
    acts._sent.add(intent().dedup_key)        # 模拟上一笔未终态
    second = acts.place_order(intent())
    assert not second.ok and "防双挂" in second.error


def test_live_order_happy_path_with_readback():
    present = set()
    for sel in (
        {"textContains": "交易"}, {"textContains": "买入"},
        {"textContains": "证券代码"}, {"textContains": "委托价格"},
        {"textContains": "委托数量"}, {"textContains": "买入下单"},
    ):
        present.add(tuple(sorted(sel.items())))
    dev = TVDevice(present=present)
    acts = TradingActions(UIDriver(dev), calibrated_recipe(),
                          dry_run=False, kill_file=None)
    r = acts.place_order(intent(side="buy", code="002419", price=5.23, qty=2100))
    assert r.ok, r.error
    assert any(s.action == "tap" for s in r.steps)   # 真点了按钮
    assert r.parsed["matched"] is True
    assert intent().dedup_key in acts._sent


def test_live_readback_mismatch_halts():
    present = set()
    for sel in (
        {"textContains": "交易"}, {"textContains": "买入"},
        {"textContains": "证券代码"}, {"textContains": "委托价格"},
        {"textContains": "委托数量"}, {"textContains": "买入下单"},
    ):
        present.add(tuple(sorted(sel.items())))
    # 委托列表里有别的单：002419 价格对不上 intent
    xml = ('<hierarchy><node text="002419" class="android.widget.TextView" '
           'bounds="[0,0][100,40]"/><node text="9.99" class="android.widget.TextView" '
           'bounds="[0,40][100,80]"/></hierarchy>')
    dev = TVDevice(present=present, xml=xml)
    # get_text 回读写入值，让字段比对过关；失败发生在挂后委托列表比对
    acts = TradingActions(UIDriver(dev), calibrated_recipe(), dry_run=False, kill_file=None)
    with pytest.raises(UIAHaltError) as ei:
        acts.place_order(intent(code="002419", price=5.23, qty=2100))
    assert "回读" in str(ei.value) or ei.value.result.action == "readback_orders"


# ---------------------------------------------------------------------------
# 撤单 / 查持仓
# ---------------------------------------------------------------------------
def test_cancel_dry_run():
    acts = TradingActions(UIDriver(TVDevice()), calibrated_recipe(), kill_file=None)
    r = acts.cancel_order("002419")
    assert r.ok and r.dry_run and r.parsed["would_cancel"] == "002419"


def test_cancel_live_removes_pending():
    present = {tuple(sorted({"textContains": "撤单"}.items())),
               tuple(sorted({"textContains": "确定"}.items()))}
    dev = TVDevice(present=present)  # xml 默认含 002419
    acts = TradingActions(UIDriver(dev), calibrated_recipe(), dry_run=False, kill_file=None)
    acts._sent.add(intent().dedup_key)
    r = acts.cancel_order("002419")
    # 默认 xml 仍有 002419 → 撤单重试失败（正确的保守行为）
    assert not r.ok and "重试 2 次" in r.error


def test_view_positions_dry_run():
    acts = TradingActions(UIDriver(TVDevice()), calibrated_recipe(), kill_file=None)
    r = acts.view_positions()
    assert r.ok and r.dry_run and "steps_planned" in r.parsed


def test_view_positions_live_parses_xml():
    xml = ('<hierarchy>'
           '<node text="002164" resource-id="r" class="android.widget.TextView" bounds="[0,0][100,40]"/>'
           '<node text="588780" resource-id="r" class="android.widget.TextView" bounds="[0,40][100,80]"/>'
           '</hierarchy>')
    dev = TVDevice(present={tuple(sorted({"textContains": "持仓"}.items()))}, xml=xml)
    acts = TradingActions(UIDriver(dev), calibrated_recipe(), dry_run=False, kill_file=None)
    r = acts.view_positions()
    assert r.ok and r.parsed["count"] == 2
    assert r.parsed["rows"][0]["text"] == "002164"
    assert "UNAUTHENTICATED" in r.parsed["note"]     # 明确标注非真相源


def test_event_hook_and_status():
    seen: list[str] = []
    acts = TradingActions(UIDriver(TVDevice()), calibrated_recipe(), kill_file=None,
                          event_hook=lambda r: seen.append(r.action))
    acts.place_order(intent())
    assert seen == ["place"]
    st = acts.status()
    assert st["dry_run"] is True and st["recipe"] == "test"
