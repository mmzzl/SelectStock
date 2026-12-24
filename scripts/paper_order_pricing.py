"""scripts/paper_order_pricing.py — 明日委托单的定价：把「挂单价基准」钉成唯一口径。

**2026-11-10 用户发现的 bug**：信号日 2026-11-10，601188 涨停收 4.61，但 nextday_order.py
拿「信号日的前一交易日收盘」4.19 当昨收，算出挂单价 4.11。而次日（盯盘日）的昨收其实是
4.61，跌停价约 4.15 —— 4.11 比跌停价还低，物理上永远不可能成交。

同类事故还有 605577：11-04 收 15.73，11-05 却挂 14.01（基于 11-03 的 14.30），
当日最低 15.00 本可成交（正确挂单价 15.73×0.98 = 15.42），白白错过。

**正确口径**：委托单是给「信号日的下一个交易日」用的，那一天的昨收 = **信号日收盘价**。
    limit_price = signal_day_close × (1 + buy_dip)
prev_close（信号日的前一交易日收盘）只用来算当日涨幅，绝不参与定价。

参数 buy_dip / 费用 / 基准定义全部来自 config/paper_book_rules.json（唯一真源），
不在这里硬编码；规则文件缺失或非 ACTIVE 时直接报错，绝不静默回退。

纯函数，不碰行情库、不写文件，方便测试注入任意收盘价。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

RULES_PATH = REPO / "config" / "paper_book_rules.json"
LOT = 100
PRICE_BASE = "signal_day_close"        # 唯一允许的基准，写进规则真源


def active_rules() -> dict:
    """复用 paper_book.active_rules()（同一份校验：缺失/损坏/非 ACTIVE 直接抛错）。"""
    from scripts.paper_book import active_rules as _active
    return _active()


def validate_limit_price(limit_price: float, signal_close: float, buy_dip: float,
                         prev_close: float | None = None,
                         limit_down_pct: float = 0.10) -> dict:
    """校验挂单价是否以「信号日收盘」为基准；返回诊断信息，异常直接抛 ValueError。

    两道硬闸：
      1. 比例闸：limit_price / signal_close 必须 ≈ 1 + buy_dip。
         用错基准日（例如拿信号日前收去乘）会立刻偏离，容差 0.6% 足够覆盖分位取整。
      2. 跌停闸：挂单价不得低于次日跌停价，否则根本不可能成交（2026-11-10 的 4.11 案例）。
    """
    if signal_close <= 0:
        raise ValueError(f"信号日收盘价必须为正，收到 {signal_close}")
    ratio = limit_price / signal_close
    if abs(ratio - (1 + buy_dip)) > 0.006:
        raise ValueError(
            f"挂单价基准错位：{limit_price:.2f} / 信号日收盘 {signal_close:.2f} = {ratio:.4f}，"
            f"应≈ {1 + buy_dip:.4f}。"
            + (f"看样子用了信号日前收 {prev_close:.2f}（{prev_close * (1 + buy_dip):.2f}）——"
               "那是算涨幅用的，不是盯盘日昨收。" if prev_close else ""))
    limit_down_ref = round(signal_close * (1 - limit_down_pct), 2)
    if limit_price < limit_down_ref:
        raise ValueError(
            f"挂单价 {limit_price:.2f} 低于次日跌停参考价 {limit_down_ref:.2f}，不可能成交")
    return {
        "price_base": PRICE_BASE,
        "price_base_close": round(signal_close, 4),
        "ratio_to_base": round(ratio, 4),
        "limit_down_ref": limit_down_ref,
    }


def compute_pricing(signal_close: float, prev_close: float, cash: float,
                    rules: dict | None = None, buy_dip: float | None = None) -> dict:
    """算出一张明日委托单的全部价格/数量/费用字段。

    signal_close : 信号日收盘价（= 盯盘日的昨收，唯一合法定价基准）
    prev_close   : 信号日前一交易日收盘价（只用于涨幅展示与审计，不参与定价）
    cash         : 可用现金
    """
    r = rules if rules is not None else active_rules()
    entry = r["entry"]
    if entry.get("price_base") != PRICE_BASE:
        raise ValueError(
            f"规则真源 entry.price_base = {entry.get('price_base')!r}，"
            f"必须是 {PRICE_BASE!r}（禁止改回「信号日前收」）")
    dip = float(entry["buy_dip"]) if buy_dip is None else float(buy_dip)
    if not -0.20 < dip < 0:
        raise ValueError(f"buy_dip 应为小幅负回落，收到 {dip}")

    limit_price = round(signal_close * (1 + dip), 2)
    check = validate_limit_price(
        limit_price, signal_close, dip, prev_close,
        limit_down_pct=float(entry.get("limit_down_pct", 0.10)))

    cost = r["cost"]
    buy_fee_pct = float(cost["commission_pct"]) + float(cost.get("transfer_fee_pct", 0.00001))
    unit_cost = limit_price * (1 + buy_fee_pct)
    qty = int(cash // (unit_cost * LOT)) * LOT
    if qty <= 0:
        raise ValueError(f"现金 {cash:,.2f} 买不起一手（挂单价 {limit_price:.2f}）")
    amount = round(qty * limit_price, 2)
    fee = round(amount * buy_fee_pct, 2)
    cash_needed = round(amount + fee, 2)

    return {
        **check,
        "prev_close": round(prev_close, 4),          # 信号日前收（算涨幅用）
        "watch_prev_close": round(signal_close, 4),  # 盯盘日昨收 = 信号日收盘（定价用）
        "est_price": round(signal_close, 4),
        "limit_price": limit_price,
        "buy_dip": dip,
        "qty": qty,
        "amount": amount,
        "amount_max": amount,
        "fee_est": fee,
        "cash_needed": cash_needed,
        "cash_available": round(cash, 2),
        "cash_left": round(cash - cash_needed, 2),
        "note": (f"盘中限价挂单：以信号日收盘 {signal_close:.2f}（即盯盘日昨收）为基准，"
                 f"回落 {abs(dip):.0%} 才接；价格到了才算成交，没到就撤单不追高。"),
    }


def observe_limit_price(signal_close: float, rules: dict | None = None,
                        buy_dip: float | None = None) -> dict:
    """观察池用：不算数量/费用，只算「若按这套策略挂单，价格应是多少」。

    2026-11-10 22:45 用户要「多盯几个」，观察票也需要一个低吸价才能判断
    「今天回落到策略价位没有」。这里与 `compute_pricing()` 共用 `entry.buy_dip`
    和 `validate_limit_price()` 两道硬闸，禁止在 nextday_order.py 里另写一份
    `× 0.98` 制造第二口径。观察票**不写账本、不产生委托**。
    """
    r = rules if rules is not None else active_rules()
    entry = r["entry"]
    if entry.get("price_base") != PRICE_BASE:
        raise ValueError(
            f"规则真源 entry.price_base = {entry.get('price_base')!r}，必须是 {PRICE_BASE!r}")
    dip = float(entry["buy_dip"]) if buy_dip is None else float(buy_dip)
    if not -0.20 < dip < 0:
        raise ValueError(f"buy_dip 应为小幅负回落，收到 {dip}")
    limit_price = round(signal_close * (1 + dip), 2)
    check = validate_limit_price(
        limit_price, signal_close, dip,
        limit_down_pct=float(entry.get("limit_down_pct", 0.10)))
    return {
        "signal_close": round(signal_close, 4),
        "limit_price": limit_price,
        "buy_dip": dip,
        "price_base": check["price_base"],
        "price_base_close": check["price_base_close"],
        "limit_down_ref": check["limit_down_ref"],
    }


if __name__ == "__main__":
    # 冒烟：601188 2026-11-10 真实案例
    out = compute_pricing(4.61, 4.19, 28525.12)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    try:
        validate_limit_price(4.11, 4.61, -0.02, prev_close=4.19)
    except ValueError as e:
        print("\n旧错误挂单价 4.11 已被拦截：", e)
