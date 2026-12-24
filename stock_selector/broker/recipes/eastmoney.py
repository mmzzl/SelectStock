#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""东方财富 App 控件 recipe —— **P0 spike 待校准占位稿**。

⚠️ 这不是可用控件表。P0 spike（docs/superpowers/specs/2026-11-02-p0-spike-checklist.md）
尚未做：下单页四要素（代码/价格/数量/按钮）未经真实 dump 证实，本文件所有
``resource-id`` 都是**有意留空的占位**，只用中文文案做弱兜底。calibration=UNVERIFIED，
TradingActions 会据此拒绝任何真机下单（dry-run 可跑通流程验证代码）。

spike 校准步骤（做完后把本文件改成 calibrated）：
  1. 平板停在东方财富「交易 → 普通买卖 → 买入页」，跑
     `python3 scripts_archive/manual/spike_uia_dump.py` 落 hierarchy.xml + 截图。
  2. 从 dump 里读出四要素真实 resource-id / text / bounds，逐个替换下面占位。
  3. 按 checklist §4 挂一张远低于市价的 100 股限价买单并撤掉，截图回执。
  4. 把 calibration 改为 RECIPE_CALIBRATED，notes 记 App 版本号与实测日期。

App 改版后必须重新校准：这是设计反目标「改版后带病运行」的防线。
"""
from __future__ import annotations

from .base import RECIPE_UNVERIFIED, BrokerRecipe
from ..uia_driver import by_desc, by_rid, by_text, by_text_contains, Selector

# ---- 占位 resource-id：spike 实测后替换。故意写成 __TODO__ 前缀，一眼可搜。 ----
def _todo(text_fallback: str) -> tuple[Selector, ...]:
    """占位槽位：只用文案兜底；真机校验时禁用的判断由 calibration 承担。"""
    return (by_text_contains(text_fallback), by_desc(text_fallback))


EASTMONEY_RECIPE = BrokerRecipe(
    broker="eastmoney",
    package="com.eastmoney.android.berlin",  # 包名来源：公开常识，spike 时 app_current() 复核
    calibration=RECIPE_UNVERIFIED,
    slots={
        # 导航：交易入口 → 买入/卖出 tab
        "open_trade": _todo("交易"),
        "tab_buy": _todo("买入"),
        "tab_sell": _todo("卖出"),
        # 下单四要素（P0 判据本体，见 checklist §3）
        "field_code": (by_text_contains("证券代码"), by_rid("__TODO__field_code")),
        "field_price": (by_text_contains("委托价格"), by_rid("__TODO__field_price")),
        "field_qty": (by_text_contains("委托数量"), by_rid("__TODO__field_qty")),
        "btn_submit_buy": (by_text("买入下单"), by_rid("__TODO__btn_buy_submit")),
        "btn_submit_sell": (by_text("卖出下单"), by_rid("__TODO__btn_sell_submit")),
        # 下单确认弹窗（不同 App 有无不定，spike 时确认）
        "btn_confirm": (by_text("确认"), by_text("确定")),
        # 委托列表 / 回读
        "open_orders": _todo("委托"),
        "order_row": (by_rid("__TODO__order_row"),),
        "order_status_filled": (by_text_contains("已成"),),
        "order_status_open": (by_text_contains("已报"), by_text_contains("未成")),
        # 撤单
        "btn_cancel": (by_text("撤单"),),
        "btn_cancel_confirm": (by_text("确定"), by_text("确认")),
        # 持仓列表
        "open_positions": _todo("持仓"),
        "position_row": (by_rid("__TODO__position_row"),),
        # 资金页（设计 §5.2 挂单前现读可用资金，偏差 >2% 停当天）
        "open_funds": _todo("资金"),
        "field_cash_available": (by_text_contains("可用资金"),),
    },
    notes=(
        "P0 未过：全部 resource-id 为 __TODO__ 占位，仅中文文案弱兜底；"
        "spike 实测前不得真机下单。App 版本号与实测日期待填。"
    ),
)
