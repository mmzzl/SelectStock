"""影子账号卖出落账的**唯一实现**（2026-11-12 05:45 口径）。

以前只有 18:10 `paper_book.py --settle` 会写 sell 流水；用户选择「盘中触价即成交即推」
之后，watcher 与结算都要落账。若两边各写一份，账本格式、现金、realized、sold_qty
迟早会漂移，所以统一抽到本模块：

    execute_sell(st, h, ...) -> rec        # 纯函数：构造流水 + 更新 state，不写盘
    append_book([rec]); save_state(st)     # 落盘由调用方做，便于注入假盘测试

口径全部读 `config/paper_book_rules.json`（execution.intraday_fill / exit / cost），
不硬编码费率、止损比例或时段。本模块不碰行情库、不发网络、不读实时快照。
"""
from __future__ import annotations

from datetime import datetime


def stop_limit_price(price: float, rules: dict, quote: dict | None = None) -> float:
    """止损挂单价 = 触发现价 × (1 + execution.intraday_fill.stop_limit.lift_pct)。

    只在触发当轮算一次并写进 state；后续轮次不再重算。挂单价按 A 股最小
    变动单位 0.01 取整（四舍五入），并钳在涨停价以内，绝不挂出涨停之上的价。
    参数全部读真源，注入假规则必须跟着变。
    """
    cfg = rules["execution"]["intraday_fill"].get("stop_limit") or {}
    lift = float(cfg.get("lift_pct", 0.005)) if cfg.get("enabled", True) else 0.0
    px = round(float(price) * (1.0 + lift) + 1e-12, 2)
    if px <= 0:
        raise ValueError(f"止损触发价必须 > 0，收到 {price}")
    return clamp_fill_price(px, quote)


def stop_limit_reached(price: float, order_price: float) -> bool:
    """现价回到挂单价之上即成交；按更优的现价成交，不按挂单价低卖。"""
    return float(price) >= float(order_price)


def stop_limit_fallback(at, rules: dict) -> bool:
    """到真源 fallback_time（默认 14:57）仍未成交 ⇒ 按现价兜底，不跨日。"""
    cfg = rules["execution"]["intraday_fill"].get("stop_limit") or {}
    s = str(cfg.get("fallback_time", "14:57"))
    hh, mm = (int(x) for x in s.split(":")[:2])
    return at.hour > hh or (at.hour == hh and at.minute >= mm)


def stop_line(h: dict, rules: dict) -> float:
    """止损线 = 买入价 × (1 + exit.stop_pct)。注入假规则时行为必须跟着变。"""
    return float(h["entry"]) * (1.0 + float(rules["exit"]["stop_pct"]))


def is_stop_triggered(price: float, h: dict, rules: dict) -> bool:
    cfg = rules["execution"]["intraday_fill"]
    return bool(cfg.get("enabled", True)) and float(price) <= stop_line(h, rules)


def clamp_fill_price(price: float, quote: dict | None) -> float:
    """成交价钳在 [跌停, 涨停]；缺涨跌停字段时原样返回（不脑补价格）。"""
    q = quote or {}
    px = float(price)
    ld, lu = q.get("limit_down"), q.get("limit_up")
    if ld:
        px = max(px, float(ld))
    if lu:
        px = min(px, float(lu))
    return px


def execute_sell(st: dict, h: dict, *, qty: int, price: float, reason: str,
                 day: str, rules: dict, plan: dict | None = None,
                 note: str | None = None, source: str = "intraday") -> dict:
    """构造一条 sell 流水并原地更新 st。返回 rec，调用方负责写盘。

    `source` 只用于审计与幂等：intraday = 盘中触价落账；
    settle_fallback = 18:10 兜底补算（watcher 挂了或到期收盘全清）。
    """
    qty = int(qty)
    if qty <= 0:
        raise ValueError("卖出股数必须 > 0")
    qty_total = int(h["qty"])
    if qty > qty_total:
        raise ValueError(f"卖出 {qty} 股超过剩余持仓 {qty_total} 股")

    fee_pct = float(rules["cost"]["sell_total_pct"])
    cost_basis = float(h["cost_basis"])
    gross = qty * float(price)
    net = gross - gross * fee_pct
    st["cash"] = float(st["cash"]) + net
    realized = net - qty * cost_basis

    orig = int(h.get("orig_qty") or qty_total)
    sold_before = int(h.get("sold_qty") or (orig - qty_total))
    rec = {
        "kind": "sell", "ts": datetime.now().isoformat(timespec="seconds"),
        "date": day, "code": h["code"], "qty": qty,
        "price": round(float(price), 3), "reason": reason,
        "ret_pct": round((float(price) * (1 - fee_pct) / cost_basis - 1) * 100, 4),
        "realized": round(realized, 2), "signal_day": h.get("signal_day"),
        "remaining_qty": qty_total - qty,
        "orig_qty": orig, "sold_qty": sold_before + qty,
        "source": source, "rule_version": rules.get("version"),
    }
    if plan:
        rec["exit_plan"] = {
            "ceiling": plan.get("ceiling"), "progress": plan.get("progress"),
            "target_cum_ratio": plan.get("target_cum_ratio"),
            "breakeven": plan.get("breakeven"), "amp_pct": plan.get("amp_pct"),
            "source": plan.get("source"), "why": plan.get("why"),
        }
        rec["note"] = note or (
            f"盘中触价：目标价 {plan.get('ceiling'):.2f}，已兑现 {plan.get('progress'):.0%}，"
            f"累计应卖 {plan.get('target_cum_ratio'):.0%} → 本次 {qty} 股")
    else:
        rec["note"] = note or f"{reason} @ {float(price):.2f}（{source}）"

    if qty >= qty_total:
        st["holding"] = None
    else:
        h["qty"] = qty_total - qty
        h["orig_qty"] = orig
        h["sold_qty"] = sold_before + qty
        h["last_exit_day"] = day
        if plan:
            h["exit_plan"] = rec["exit_plan"]
        st["holding"] = h
    return rec


def already_filled_today(book: list[dict], day: str, code: str) -> bool:
    """18:10 结算的幂等闸：当天该票已有任何 sell 流水就不再重复卖。"""
    return any(r.get("kind") == "sell" and str(r.get("date")) == str(day)
               and str(r.get("code")) == str(code) for r in book)
