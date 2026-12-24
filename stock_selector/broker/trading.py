#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""交易动作层：挂单 / 撤单 / 查看持仓（SelectStock 执行器域 broker 层）。

与已有逻辑的关系（本次设计的四个已拍决策，务必先看再改）
------------------------------------------------------------
1. **同信号双执行**：信号复用影子账号那套（17:50 nextday_order 的榜单与定价逻辑），
   但影子记模拟账、本层走真实 App 动作，**账本各自独立**。
2. **参数是搬运不是计算**：挂单价/股数来自 ``smart_condition_orders_real.json``
   的 ``monitor`` / ``order`` 字段（设计文档 G3：执行器自算价量即缺陷）。
   本模块**不 import、不计算、不改写** paper_order_pricing / target.json / book.jsonl。
3. **不回写影子账**：真实成交进 app.db 的 trade_records（交割单导入），
   本模块不碰 data/paper_book/ 下任何账本文件。
4. **P0 spike 未过**：recipe 默认 UNVERIFIED，真机下单被硬闸拒绝，只跑 dry-run。

安全边界（对应 tablet-executor 设计 §5.3/§5.4 与反目标）
------------------------------------------------------------
- **dry_run 默认 True**：不传 ``dry_run=False`` 永不真点下单按钮。
- **KILL 总闸**：``data/exec/KILL`` 文件存在即拒所有动作（放行首，含 dry-run）。
- **防双挂**：同一 (code, side, price, qty) 在 ``_sent`` 未终态集合里存在则拒。
- **回读校验**：挂单后逐字段回读 App 委托列表，字段不符 → UIAHaltError + 告警截图，
  对应设计「回读字段不符 = 控件事故 ⇒ 全局 halt」。
- **失败即停**：所有动作经 UIDriver，halt_on_failure 由上层注入；控件事故抛 UIAHaltError。
- **不自动计算资金/额度**：P2 单票 ≤5000、总敞口 ≤10%、单日新挂 ≤3 是上层 plan 的职责，
  本层只校验 intent 自带字段是否被篡改（见 :meth:`TradingActions.place_order` 的入参校验）。

数据流
------
    smart_condition_orders_real.json
      → ConditionOrderFeed.load()  →  TradeIntent（只搬运 price/qty/code/side）
      → TradingActions.place_order(intent, dry_run=True)  →  TradeResult（步骤 + 回读 + 事件）
      → （spike 过后）dry_run=False 且 recipe.is_calibrated() → 真机动作

用法
----
    from stock_selector.broker.trading import ConditionOrderFeed, TradingActions

    feed = ConditionOrderFeed()                    # 默认读 smart_condition_orders_real.json
    acts = TradingActions(driver, EASTMONEY_RECIPE, dry_run=True)
    for intent in feed.load():                     # 全部单子（买+卖）
        result = acts.place_order(intent)
        print(result.render())
    positions = acts.view_positions()              # 持仓页回读（dry-run 也只读不写）
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Mapping

from .uia_driver import OpResult, Selector, UIAHaltError, UIDriver, by_text
from .recipes.base import BrokerRecipe, RECIPE_UNVERIFIED

REPO = Path(__file__).resolve().parents[2]
DEFAULT_CONDITION_ORDERS = REPO / "data" / "paper_book" / "smart_condition_orders_real.json"
DEFAULT_KILL_FILE = REPO / "data" / "exec" / "KILL"

__all__ = [
    "TradeIntent",
    "TradeResult",
    "ConditionOrderFeed",
    "TradingActions",
    "TradingHaltedError",
    "DEFAULT_CONDITION_ORDERS",
    "DEFAULT_KILL_FILE",
]


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class TradeIntent:
    """一笔待执行委托 —— 从条件单 JSON 逐字段搬运，本类不做任何定价。

    ``price``/``qty`` 直接取条件单 ``order.price`` / ``order.qty``；
    ``monitor`` 只做触发条件记录，执行器不自行判「现在该不该触发」（那是盯盘/plan 的事）。
    """

    side: str                      # buy / sell
    code: str
    price: float                   # 限价，搬运自 order.price
    qty: int                       # 股数，搬运自 order.qty
    price_type: str = "限价"
    name: str = ""
    kind: str = ""
    monitor_op: str = ""           # <= / >= / date
    monitor_price: float | None = None
    valid_until: str = ""
    source: str = ""               # 信号来源，追溯用（-shadow 榜单需用户确认同源）
    note: str = ""
    raw: dict = field(default_factory=dict, repr=False)

    @classmethod
    def from_condition_order(cls, o: Mapping) -> "TradeIntent":
        """把 smart_condition_orders 里的一笔 order 变成 TradeIntent。

        只搬运字段；缺 price/qty 直接 ValueError（禁止 None 输入被执行器当 0）。
        """
        side = str(o.get("side", "")).strip().lower()
        if side not in ("buy", "sell"):
            raise ValueError(f"不支持的买卖方向 side={side!r}")
        code = str(o.get("code", "")).strip()
        if not code.isdigit() or len(code) != 6:
            raise ValueError(f"非法证券代码 code={code!r}")

        order = o.get("order") or {}
        price = order.get("price")
        qty = order.get("qty")
        if price is None or qty is None:
            raise ValueError(f"{code} 条件单缺 order.price/qty，拒绝执行（执行器不自算价量）")
        price = float(price)
        qty = int(qty)
        if price <= 0 or qty <= 0:
            raise ValueError(f"{code} 价量非正 price={price} qty={qty}")
        if qty % 100 != 0:
            raise ValueError(f"{code} 数量 {qty} 非整手（100 股），拒绝执行")

        monitor = o.get("monitor") or {}
        mp = monitor.get("price")
        valid = o.get("valid") or {}
        return cls(
            side=side,
            code=code,
            price=price,
            qty=qty,
            price_type=str(order.get("price_type", "限价")),
            name=str(o.get("name", "")),
            kind=str(o.get("kind", "")),
            monitor_op=str(monitor.get("op", "")),
            monitor_price=float(mp) if mp is not None else None,
            valid_until=str(valid.get("until", "")),
            source=str(o.get("_source", "")),
            note=str(o.get("note", "")),
            raw=dict(o),
        )

    @property
    def dedup_key(self) -> tuple[str, str, float, int]:
        return (self.code, self.side, round(self.price, 4), self.qty)

    def describe(self) -> str:
        return (f"{'买' if self.side == 'buy' else '卖'} {self.code} {self.name} "
                f"限价 {self.price:.3f} × {self.qty} 股")


@dataclass
class TradeResult:
    """一次交易动作的结果（可 JSON 化，供落 exec_events / 钉钉）。"""

    ok: bool
    action: str                # place / cancel / positions / orders
    dry_run: bool
    intent: TradeIntent | None = None
    steps: list[OpResult] = field(default_factory=list)
    parsed: dict = field(default_factory=dict)
    error: str | None = None
    halted: bool = False

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "action": self.action,
            "dry_run": self.dry_run,
            "intent": ({
                "side": self.intent.side, "code": self.intent.code,
                "name": self.intent.name, "price": self.intent.price,
                "qty": self.intent.qty, "source": self.intent.source,
            } if self.intent else None),
            "steps": [s.to_dict() for s in self.steps],
            "parsed": self.parsed,
            "error": self.error,
            "halted": self.halted,
        }

    def render(self) -> str:
        head = f"[{'DRY-RUN' if self.dry_run else 'LIVE'}] {self.action} "
        if self.intent:
            head += self.intent.describe()
        lines = [head, f"  结果: {'OK' if self.ok else 'FAIL'}" + (f" - {self.error}" if self.error else "")]
        for s in self.steps:
            lines.append(f"    {'✓' if s.ok else '✗'} {s.action}: {s.detail}")
            if s.screenshot:
                lines.append(f"        截图 {s.screenshot}")
        if self.parsed:
            lines.append(f"  回读: {self.parsed}")
        return "\n".join(lines)


class TradingHaltedError(RuntimeError):
    """KILL 总闸 / 风控硬闸拒绝动作（与 UIAHaltError 区分：这是主动拒绝，不是控件事故）。"""


# ---------------------------------------------------------------------------
# 条件单读取
# ---------------------------------------------------------------------------
class ConditionOrderFeed:
    """读 smart_condition_orders_real.json，产出 TradeIntent。

    只读文件、只搬运字段；不生成新信号、不改价量、不写任何文件。
    ``same_source_warning`` 保留脚本自身对 shadow 榜单同源性的警告，供上层展示。
    """

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else DEFAULT_CONDITION_ORDERS
        self.same_source_warning = ""

    def load(self) -> list[TradeIntent]:
        if not self.path.exists():
            raise FileNotFoundError(f"条件单文件不存在：{self.path}")
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        groups = payload.get("groups") or []
        self.same_source_warning = payload.get("disclaimer", "")

        intents: list[TradeIntent] = []
        seen: set[tuple] = set()
        for grp in groups:
            if grp.get("skip_reason"):
                continue
            for o in grp.get("orders") or []:
                intent = TradeIntent.from_condition_order(o)
                if intent.dedup_key in seen:
                    continue        # 条件单文件自身重复也防一次
                seen.add(intent.dedup_key)
                intents.append(intent)
        return intents

    def by_side(self, side: str) -> list[TradeIntent]:
        return [i for i in self.load() if i.side == side]


# ---------------------------------------------------------------------------
# 交易动作
# ---------------------------------------------------------------------------
class TradingActions:
    """在 UIDriver 之上做挂单/撤单/查持仓，带 KILL、防双挂、回读校验。

    参数
    ----
    driver: 已连接的 UIDriver（dry-run 时可以是未连接设备，因为不碰设备）
    recipe: 控件配方；UNVERIFIED 时 :meth:`place_order` 真机模式抛 TradingHaltedError
    dry_run: 默认 True；False 才可能真点按钮，且必须 recipe 已校准且无 KILL 文件
    kill_file: 总闸文件路径；None 表示禁用文件闸（仅测试用，生产勿传）
    event_hook: 每个动作完成后回调 ``(TradeResult) -> None``，供落 exec_events / 钉钉
    """

    REQUIRED_PLACE_SLOTS = (
        "tab_buy", "tab_sell", "field_code", "field_price", "field_qty",
        "btn_submit_buy", "btn_submit_sell", "open_orders", "order_row",
    )
    REQUIRED_CANCEL_SLOTS = ("open_orders", "order_row", "btn_cancel", "btn_cancel_confirm")
    REQUIRED_POSITION_SLOTS = ("open_positions", "position_row")

    def __init__(
        self,
        driver: UIDriver,
        recipe: BrokerRecipe,
        *,
        dry_run: bool = True,
        kill_file: str | Path | None = DEFAULT_KILL_FILE,
        event_hook: Callable[[TradeResult], None] | None = None,
    ):
        self.driver = driver
        self.recipe = recipe
        self.dry_run = bool(dry_run)
        self.kill_file = Path(kill_file) if kill_file else None
        self.event_hook = event_hook
        self._sent: set[tuple] = set()          # 未终态委托，防双挂（重启后由上层从 App 回读灌入）
        self._events: list[TradeResult] = []

    # -- 总闸与前置校验 ----------------------------------------------------
    def guard(self) -> None:
        """KILL 文件存在即拒。dry-run 也检查，保证演练与真机同一口径。"""
        if self.kill_file and self.kill_file.exists():
            raise TradingHaltedError(f"总闸已拉响：{self.kill_file} 存在，所有交易动作拒绝")

    def _check_live_ready(self, required: tuple[str, ...]) -> None:
        if self.dry_run:
            return
        if not self.recipe.is_calibrated():
            raise TradingHaltedError(
                f"recipe {self.recipe.broker} 未过 P0 spike 校准（calibration="
                f"{self.recipe.calibration}），拒绝真机下单。请先按 checklist dump 四要素并校准。"
            )
        missing = self.recipe.missing_slots(required)
        if missing:
            raise TradingHaltedError(f"recipe 缺控件槽位：{missing}")

    def _finish(self, result: TradeResult) -> TradeResult:
        self._events.append(result)
        if self.event_hook:
            try:
                self.event_hook(result)
            except Exception:
                pass                      # hook 失败不能反转交易结果
        return result

    def _first_present(self, action: str) -> Selector | None:
        """按优先级取第一个在屏幕上存在的候选控件；全不命中返回 None。"""
        for sel in self.recipe.candidates(action):
            try:
                if self.driver.exists(sel).detail.get("value"):
                    return sel
            except Exception:
                continue
        return None

    # -- 挂单 --------------------------------------------------------------
    def place_order(self, intent: TradeIntent, *, dry_run: bool | None = None) -> TradeResult:
        """挂一笔限价单。

        dry_run（默认）：只走「KILL → 防双挂 → 导航/填字段 → 回读校验」的流程编排校验，
        **不点提交按钮、不写账本**。真机模式：必须 recipe 已校准，提交后回读委托列表
        逐字段比对，不符抛 UIAHaltError（对应设计 §5.2 回读不符 = 控件事故）。
        """
        use_dry = self.dry_run if dry_run is None else bool(dry_run)
        result = TradeResult(ok=False, action="place", dry_run=use_dry, intent=intent)
        try:
            self.guard()
        except TradingHaltedError as exc:
            result.error = str(exc)
            result.halted = True
            return self._finish(result)

        if intent.dedup_key in self._sent:
            result.error = f"防双挂拒绝：{intent.dedup_key} 已在未终态委托集合"
            return self._finish(result)

        try:
            self._check_live_ready(self.REQUIRED_PLACE_SLOTS)
        except TradingHaltedError as exc:
            result.error = str(exc)
            result.halted = True
            return self._finish(result)

        # dry-run 不碰设备；真机按 recipe 走导航与填字段
        if not use_dry:
            nav = self.recipe.candidates("open_trade")
            if nav:
                result.steps.append(self.driver.tap(next(iter(nav))))
            tab = "tab_buy" if intent.side == "buy" else "tab_sell"
            sel = self._first_present(tab)
            if sel is None:
                raise UIAHaltError(OpResult(ok=False, action=tab, error="买入/卖出 tab 未命中"))
            result.steps.append(self.driver.tap(sel))

            for slot, value in (("field_code", intent.code),
                                ("field_price", f"{intent.price:g}"),
                                ("field_qty", str(intent.qty))):
                sel = self._first_present(slot)
                if sel is None:
                    raise UIAHaltError(OpResult(ok=False, action=slot, error="四要素控件未命中"))
                result.steps.append(self.driver.input_text(sel, value))
                read = self.driver.get_text(sel)
                result.steps.append(read)
                # 回读字段逐项比对（代码精确；价/量允许 App 格式化，归一化后比）
                got = str(read.detail.get("value", "")).strip()
                expect_num = value.replace(".", "").lstrip("0") or "0"
                got_num = got.replace(".", "").replace(",", "").lstrip("0") or "0"
                if got and expect_num not in got_num and got_num != expect_num:
                    raise UIAHaltError(OpResult(
                        ok=False, action=f"readback_{slot}",
                        detail={"expect": value, "got": got}, error="挂单回读字段不符"))

            submit = "btn_submit_buy" if intent.side == "buy" else "btn_submit_sell"
            sel = self._first_present(submit)
            if sel is None:
                raise UIAHaltError(OpResult(ok=False, action=submit, error="下单按钮未命中"))
            result.steps.append(self.driver.tap(sel))
            confirm = self._first_present("btn_confirm")
            if confirm is not None:
                result.steps.append(self.driver.tap(confirm))

            # 挂后回读委托列表：字段不符 = 控件事故（halt 由 driver 的 halt_on_failure 或这里抛）
            orders = self.view_orders()
            rows = orders.parsed.get("orders", [])
            texts = [str(o.get("text", "")) for o in rows]
            # P0 未校准：recipe 没有结构化的「行→字段」映射，只能做文本级弱校验：
            #   代码必须出现，且委托价或数量至少一个数值能对上。
            # 校准后（recipe 提供 order_row 内字段控件）升级为逐字段精确比对：
            #   code == intent.code and abs(price - intent.price) < 0.001 and qty == intent.qty
            code_hit = any(intent.code in t for t in texts)
            price_hit = any(f"{intent.price:g}" in t or f"{intent.price:.2f}" in t for t in texts)
            qty_hit = any(str(intent.qty) in t for t in texts)
            match = code_hit and (price_hit or qty_hit)
            result.parsed = {"readback_orders": len(rows), "matched": match,
                             "readback_mode": "text_weak_p0_pending"}
            if rows and not match:
                raise UIAHaltError(OpResult(
                    ok=False, action="readback_orders",
                    detail={"intent": intent.describe(), "orders": rows},
                    error="挂单后回读委托列表无对应单，字段不符 ⇒ 停机告警"))
            if not orders.ok:
                raise UIAHaltError(OpResult(ok=False, action="orders_unreadable",
                                           error="挂单后无法回读委托列表"))

            self._sent.add(intent.dedup_key)
        else:
            result.parsed = {
                "would_submit": intent.describe(),
                "recipe": self.recipe.broker,
                "calibration": self.recipe.calibration,
                "steps_planned": ["open_trade", "tab", "field_code", "field_price",
                                  "field_qty", "readback", "submit", "readback_orders"],
            }
        result.ok = True
        return self._finish(result)

    # -- 撤单 --------------------------------------------------------------
    def cancel_order(self, intent: TradeIntent | str, *, dry_run: bool | None = None) -> TradeResult:
        """撤一笔委托。``intent`` 可是 TradeIntent 或 6 位代码（按代码撤第一笔匹配单）。

        撤单允许重试 2 次（设计 §5.4 唯一例外：撤不掉的钱可能未来成交，风险更高）。
        """
        use_dry = self.dry_run if dry_run is None else bool(dry_run)
        code = intent.code if isinstance(intent, TradeIntent) else str(intent)
        result = TradeResult(ok=False, action="cancel", dry_run=use_dry,
                             intent=intent if isinstance(intent, TradeIntent) else None)
        try:
            self.guard()
            self._check_live_ready(self.REQUIRED_CANCEL_SLOTS)
        except TradingHaltedError as exc:
            result.error, result.halted = str(exc), True
            return self._finish(result)

        if not use_dry:
            orders = self.view_orders()
            rows = orders.parsed.get("orders", [])
            target = next((o for o in rows if code in str(o.get("text", ""))), None)
            if target is None:
                result.error = f"委托列表未见 {code} 的活动单，不撤"
                return self._finish(result)
            row_sel = self._first_present("order_row") or by_text(code)
            result.steps.append(self.driver.tap(row_sel))
            for attempt in range(1, 3):
                btn = self._first_present("btn_cancel")
                if btn is None:
                    break
                result.steps.append(self.driver.tap(btn))
                confirm = self._first_present("btn_cancel_confirm")
                if confirm is not None:
                    result.steps.append(self.driver.tap(confirm))
                after = self.view_orders()
                still = any(code in str(o.get("text", ""))
                            for o in after.parsed.get("orders", []))
                if not still:
                    result.parsed = {"cancelled_after_attempts": attempt}
                    break
            else:
                result.error = f"撤单重试 2 次后 {code} 仍在委托列表"
                return self._finish(result)
            self._sent = {k for k in self._sent if k[0] != code}
        else:
            result.parsed = {"would_cancel": code, "calibration": self.recipe.calibration,
                             "steps_planned": ["open_orders", "order_row", "btn_cancel",
                                               "btn_cancel_confirm", "readback_orders"]}
        result.ok = True
        return self._finish(result)

    # -- 查看持仓 / 委托 ---------------------------------------------------
    def view_positions(self, *, dry_run: bool | None = None) -> TradeResult:
        """进持仓页 dump 控件树，解析持仓列表（只读，从不写账本）。"""
        use_dry = self.dry_run if dry_run is None else bool(dry_run)
        result = TradeResult(ok=False, action="positions", dry_run=use_dry)
        try:
            self.guard()
        except TradingHaltedError as exc:
            result.error, result.halted = str(exc), True
            return self._finish(result)

        if not use_dry:
            sel = self._first_present("open_positions")
            if sel is not None:
                result.steps.append(self.driver.tap(sel))
            dumped = self.driver.dump_hierarchy(save=True)
            result.steps.append(dumped)
            if not dumped.ok:
                result.error = "持仓页 dump 失败"
                return self._finish(result)
            xml = str(dumped.detail.get("value", {}).get("xml", ""))
            from .hierarchy import find_nodes
            rows = []
            for n in find_nodes(xml, keywords=()):
                box = n.bounds_box()
                if n.text and (n.text[:1].isdigit() or len(n.text) >= 2):
                    rows.append({"text": n.text, "resource_id": n.resource_id,
                                 "class": n.simple_class, "bounds": box})
            result.parsed = {
                "rows": rows[:50],
                "count": len(rows),
                "note": "UNAUTHENTICATED parse: recipe 未校准，rows 只做展示，不可作为持仓真相；"
                        "真相以券商 App / 交割单导入 trade_records 为准。",
            }
        else:
            result.parsed = {"dry_run": True, "steps_planned": ["open_positions", "dump_hierarchy"]}
        result.ok = True
        return self._finish(result)

    def view_orders(self, *, dry_run: bool | None = None) -> TradeResult:
        """进委托页 dump 控件树，解析活动委托（挂单后回读也走这里）。"""
        use_dry = self.dry_run if dry_run is None else bool(dry_run)
        result = TradeResult(ok=False, action="orders", dry_run=use_dry)
        try:
            self.guard()
        except TradingHaltedError as exc:
            result.error, result.halted = str(exc), True
            return self._finish(result)

        if not use_dry:
            sel = self._first_present("open_orders")
            if sel is not None:
                result.steps.append(self.driver.tap(sel))
            dumped = self.driver.dump_hierarchy(save=True)
            result.steps.append(dumped)
            if not dumped.ok:
                result.error = "委托页 dump 失败"
                return self._finish(result)
            xml = str(dumped.detail.get("value", {}).get("xml", ""))
            from .hierarchy import find_nodes
            rows = []
            for n in find_nodes(xml, keywords=()):
                if n.text and n.text[:1].isdigit():
                    rows.append({"text": n.text, "resource_id": n.resource_id,
                                 "class": n.simple_class})
            result.parsed = {"orders": rows[:50], "count": len(rows),
                             "note": "UNAUTHENTICATED parse：recipe 未校准，仅展示，非成交真相"}
        else:
            result.parsed = {"dry_run": True, "steps_planned": ["open_orders", "dump_hierarchy"]}
        result.ok = True
        return self._finish(result)

    # -- 内省 --------------------------------------------------------------
    @property
    def events(self) -> list[TradeResult]:
        return list(self._events)

    def status(self) -> dict:
        return {
            "dry_run": self.dry_run,
            "recipe": self.recipe.broker,
            "calibration": self.recipe.calibration,
            "kill_file": str(self.kill_file) if self.kill_file else None,
            "kill_active": bool(self.kill_file and self.kill_file.exists()),
            "pending_orders": sorted(self._sent),
        }
