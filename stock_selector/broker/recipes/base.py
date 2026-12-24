#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""recipe 基类：声明交易动作需要的控件槽位与校准状态。

设计意图（对应 tablet-executor 设计文档 §9 / P0 spike checklist）：
  - recipe 是「控件坐标字典」，每个槽位 name → 一组候选 Selector（按优先级）。
    运行时按序尝试，第一个命中的即用；这样 spike 实测后只改 recipe，不动动作代码。
  - ``calibration`` 标记该 recipe 是否经过真实交易页 dump 校准。
    UNVERIFIED 时 TradingActions 拒绝真机下单（只跑 dry-run），避免拿臆测的控件
    在真实资金账户上盲点——这是设计的反目标「静默失败」的防线。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

from ..uia_driver import Selector

__all__ = ["RECIPE_UNVERIFIED", "RECIPE_CALIBRATED", "BrokerRecipe"]

RECIPE_UNVERIFIED = "unverified_p0_pending"
RECIPE_CALIBRATED = "calibrated_by_p0_spike"


@dataclass(frozen=True)
class BrokerRecipe:
    """一个券商 App 的控件配方。

    字段
    ----
    broker: 券商标识（eastmoney / ...）
    package: App 包名
    calibration: 校准状态，UNVERIFIED 时动作层禁止真机下单
    slots: 动作名 → 候选 Selector 元组（按优先级，第一个存在的生效）
    notes: 人工备注（哪些槽位是猜测、spike 时重点核对什么）
    """

    broker: str
    package: str
    calibration: str = RECIPE_UNVERIFIED
    slots: Mapping[str, tuple[Selector, ...]] = field(default_factory=dict)
    notes: str = ""

    def candidates(self, action: str) -> tuple[Selector, ...]:
        """取某动作的候选选择器；未定义返回空元组。"""
        return self.slots.get(action, ())

    def is_calibrated(self) -> bool:
        return self.calibration == RECIPE_CALIBRATED

    def missing_slots(self, required: tuple[str, ...]) -> list[str]:
        """列出缺失的必填槽位，供 dry-run 报告与真机前置校验。"""
        return [a for a in required if not self.slots.get(a)]

    def describe(self) -> dict:
        return {
            "broker": self.broker,
            "package": self.package,
            "calibration": self.calibration,
            "slots": {k: [s.describe() for s in v] for k, v in self.slots.items()},
            "notes": self.notes,
        }
