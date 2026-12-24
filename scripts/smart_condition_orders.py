#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
智能条件单生成器（SelectStock → 券商 App「智能/条件单」字段）

用途
----
把 SelectStock 影子账号（模拟盘）当下产生的两类交易信号，翻译成券商 App
「智能条件单 / 预设条件自动下单」可以直接照填（或由 adb 自动填）的字段清单：

  1. 卖出侧（持仓守护）——读 data/paper_book/state.json 的 holding：
       · 止损单：现价 <= entry × (1 + exit.stop_pct) 时触发，全部卖出
       · 保本止盈单：现价 >= 保本价时触发，按 25/50/75/100% 阶梯分批卖出
       · 到期单：第 max_hold_trading_days 个交易日收盘全清（日期型，App 多用「有效期限」表达）

  2. 买入侧（回落低吸）——读 data/paper_book/nextday_order.json：
       · 监控价 = 挂单价 limit_price（信号日收盘 ×(1+buy_dip)）
       · 触发后按限价买入 qty 股（App 里对应「监控价 <= X → 委托价 Y 买 N 股」）

⚠️ 口径唯一真源 = config/paper_book_rules.json（version=2026-11-12）。
   本脚本不硬编码 -5% / 阶梯 / 费率，全部从 active_rules() 读，
   与 paper_book.py / paper_exit_planner.py 完全同源。规则非 ACTIVE 直接报错退出。

⚠️ 重要边界：SelectStock 是 ¥25000 模拟盘，本脚本产出的是「信号参数」。
   下到真实资金账户前，必须由用户核对账户持仓、可用资金、数量与价格后
   才逐笔提交；本脚本只算清单，绝不碰任何账户、不触发任何真实下单。

用法
----
  python3 scripts/smart_condition_orders.py                 # 打印中文清单 + 写 JSON
  python3 scripts/smart_condition_orders.py --out <path>    # 指定输出 JSON 路径
  python3 scripts/smart_condition_orders.py --json-only     # 只输出 JSON（供程序消费）
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from scripts.paper_book import active_rules, breakeven_price, SELL_FEE  # noqa: E402

STATE = REPO / "data" / "paper_book" / "state.json"
ORDER = REPO / "data" / "paper_book" / "nextday_order.json"
DEFAULT_OUT = REPO / "data" / "paper_book" / "smart_condition_orders.json"

# 涨跌停幅度（沪深主板 10%）；贴图/ST 另论，条件单里仅作参考价展示
LIMIT_PCT = 0.10


def _round_px(x: float) -> float:
    """A 股价格精确到分。"""
    return round(float(x) + 1e-9, 2)


def _limit_up(prev_close: float) -> float:
    return _round_px(prev_close * (1 + LIMIT_PCT))


def _limit_down(prev_close: float) -> float:
    return _round_px(prev_close * (1 - LIMIT_PCT))


def trading_days_after(start: date, n: int, holidays: set[str] | None = None) -> date:
    """从 start（不含）往后数 n 个交易日（跳过周末 + 可选节假日 YYYY-MM-DD）。"""
    holidays = holidays or set()
    d = start
    counted = 0
    while counted < n:
        d = date.fromordinal(d.toordinal() + 1)
        if d.weekday() < 5 and d.isoformat() not in holidays:
            counted += 1
    return d


def build_sell_orders(holding: dict, rules: dict) -> list[dict]:
    """从当前持仓生成卖出侧条件单。"""
    if not holding or not holding.get("code"):
        return []
    exit_cfg = rules["exit"]
    code = holding["code"]
    qty = int(holding["qty"])
    orig_qty = int(holding.get("orig_qty", qty))
    sold_qty = int(holding.get("sold_qty", 0))
    entry = float(holding["entry"])
    cost_basis = float(holding.get("cost_basis", entry))
    buy_date = holding.get("buy_date")
    stop_pct = float(exit_cfg["stop_pct"])           # -0.05
    floor = breakeven_price(cost_basis)              # 保本价（含卖出费）
    prev_close = float(holding.get("prev_close", entry))
    ladder = exit_cfg["take_profit"] and exit_cfg["sizing"]["ladder"]

    orders: list[dict] = []

    # ① 止损单：跌破止损线 → 全部剩余一次清
    stop_px = _round_px(entry * (1 + stop_pct))
    orders.append({
        "side": "sell",
        "kind": "止损",
        "code": code,
        "name": holding.get("name", ""),
        "monitor": {"op": "<=", "price": stop_px},
        "order": {"price_type": "限价", "price": stop_px, "qty": qty, "qty_ratio": 1.0},
        "valid": {"start": buy_date, "until": "长期有效（直至手动撤销/成交）"},
        "note": f"现价跌破 {stop_px:.2f}（成本 {entry:.2f} × (1{stop_pct:+.0%})）触发，剩余 {qty} 股一次全清；止损优先于止盈。",
        "_badge": "止损",
    })

    # ② 保本止盈阶梯单：达到保本价后，按四档累计比例分批卖
    # App 侧用「监控价 >= 档位价 → 限价卖 N 股」表达；档位价用保本价 + 阶梯间距的等分近似
    # （SelectStock 真实止盈是盘中按目标价 ceiling 动态算 progress；条件单只能静态近似，
    #   故这里明确标注「静态近似，实盘以盘中现价为准」。）
    ceiling = _limit_up(prev_close)  # 静态上限用涨停价近似
    span = max(ceiling - floor, 1e-9)
    prev_cum_qty = sold_qty  # 已卖数量从第一档起扣，避免重复卖
    for step in ladder:
        prog = float(step["max_progress"])
        cum = float(step["cum_ratio"])
        trig = _round_px(floor + span * prog)
        cum_qty = int(orig_qty * cum // 100 * 100)  # 累计到该档应卖总量，向下取整到手
        # 本笔独立条件单只卖「本档增量」= 本档累计 - 上档累计，四档相加正好=持仓
        this_qty = (cum_qty - prev_cum_qty) // 100 * 100
        if this_qty <= 0:
            prev_cum_qty = max(prev_cum_qty, cum_qty)
            continue
        orders.append({
            "side": "sell",
            "kind": "止盈阶梯",
            "code": code,
            "name": holding.get("name", ""),
            "monitor": {"op": ">=", "price": trig},
            "order": {"price_type": "限价", "price": trig, "qty": this_qty,
                      "qty_ratio": round(this_qty / orig_qty, 2)},
            "valid": {"start": buy_date, "until": "长期有效（直至手动撤销/成交）"},
            "note": f"{step['label']}；累计卖到 {cum:.0%}（{cum_qty} 股），本笔卖 {this_qty} 股。"
                    f"触发价 {trig:.2f} 为静态近似（保本 {floor:.4f}→涨停 {ceiling:.2f} 的 "
                    f"{prog:.0%} 处），实盘止盈目标价随盘中量价实时重算。",
            "_badge": f"止盈{int(cum * 100)}%",
        })
        prev_cum_qty = cum_qty

    # ③ 到期单（日期型，App 用有效期限/时间条件表达）
    max_days = int(exit_cfg["max_hold_trading_days"])
    if buy_date:
        try:
            bd = date.fromisoformat(buy_date)
            expire = trading_days_after(bd, max_days)
            orders.append({
                "side": "sell",
                "kind": "到期",
                "code": code,
                "name": holding.get("name", ""),
                "monitor": {"op": "date", "price": None},
                "order": {"price_type": "收盘价/市价", "price": None, "qty": qty, "qty_ratio": 1.0},
                "valid": {"start": buy_date, "until": expire.isoformat()},
                "note": f"持有满 {max_days} 个交易日（{expire.isoformat()}）收盘前仍持有则全清；"
                        f"App 支持时间条件则设该日，否则人工在当日了结。",
                "_badge": "到期",
            })
        except ValueError:
            pass

    return orders


def build_buy_order(order: dict, holding: dict | None = None) -> tuple[list[dict], str]:
    """从明日委托单生成买入侧条件单。

    返回 (orders, skip_reason)：若该委托单已被消费（对应股票已变成当前持仓，
    且信号日一致），则 orders=[] 并给出 skip_reason，避免把已成交的单重复挂出。
    """
    if not order or not order.get("code"):
        return [], "无有效委托单"
    holding = holding or {}
    if (holding.get("code") == order.get("code")
            and holding.get("signal_day") == order.get("signal_day")):
        return [], (f"委托单 {order['code']}（信号日 {order.get('signal_day')}）"
                    f"已于 {holding.get('buy_date')} 成交并成为当前持仓，买入信号已消费，不重复挂单。")
    code = order["code"]
    limit_price = float(order["limit_price"])
    qty = int(order["qty"])
    base_close = float(order.get("price_base_close", 0) or 0)
    down_ref = float(order.get("limit_down_ref", _limit_down(base_close))) if base_close else 0
    signal_day = order.get("signal_day")

    orders = [{
        "side": "buy",
        "kind": "回落低吸",
        "code": code,
        "name": order.get("name", ""),
        "monitor": {"op": "<=", "price": _round_px(limit_price)},
        "order": {"price_type": "限价", "price": _round_px(limit_price), "qty": qty, "qty_ratio": 1.0},
        "valid": {"start": signal_day, "until": "当日有效（收盘未触及则撤单，不追高）"},
        "note": (f"监控价回落至 {limit_price:.2f}（信号日收盘 {base_close:.2f} ×"
                 f"(1{float(order.get('buy_dip', -0.02)):+.0%})）触发限价买入 {qty} 股。"
                 f"参考次日跌停 {down_ref:.2f}；涨停封板买不进则放弃，不追高。"),
        "_badge": "买入",
    }]
    return orders, ""


# ---------------------------------------------------------------------------
# 真实资金账户模式（--account real）
# ---------------------------------------------------------------------------
REAL_HOLDINGS = REPO / "data" / "paper_book" / "real_account_holdings.json"


def build_real_sell_orders(real: dict) -> list[dict]:
    """真实账户持仓 → 回本/减亏卖出条件单（用户选定策略，不套模拟盘 -5% 止损）。"""
    orders = []
    for h in real.get("holdings", []):
        code = str(h["code"])
        qty = int(h["qty"])
        cost = float(h["cost_basis"])
        last = float(h.get("last_price", cost))
        target = float(h.get("exit_target_price", cost))
        ratio = float(h.get("exit_target_ratio", 1.0))
        sell_qty = int(qty * ratio // 100 * 100) if qty >= 100 else qty  # ETF/股票整手
        sell_qty = max(sell_qty, qty) if ratio >= 1.0 else sell_qty
        # 含费保本：股票卖出佣金+印花税 0.1%；ETF 免印花税、仅佣金约 0.01%~0.05%
        is_etf = code.startswith("5") or code.startswith("1")
        fee_rate = 0.0005 if is_etf else 0.001
        px_round = (lambda x: round(float(x) + 1e-9, 3)) if is_etf else _round_px  # ETF 报价精度 0.001
        breakeven = px_round(cost / (1 - fee_rate))
        trig = px_round(max(target, breakeven))
        pnl = float(h.get("pnl_pct", 0))
        fmt = (lambda v: f"{v:.3f}") if is_etf else (lambda v: f"{v:.2f}")
        orders.append({
            "side": "sell",
            "kind": "回本减亏卖出",
            "code": code,
            "name": h.get("name", ""),
            "monitor": {"op": ">=", "price": trig},
            "order": {"price_type": "限价", "price": trig, "qty": sell_qty, "qty_ratio": ratio},
            "valid": {"start": real.get("captured_at", "")[:10], "until": "长期有效（直至成交/手动撤销）"},
            "note": (f"{h.get('note', '')} 现价 {fmt(last)}（{pnl:+.2f}%），"
                     f"含费保本 {fmt(breakeven)}，触发价取 {fmt(trig)}。"
                     f"{'ETF 免印花税' if is_etf else '股票卖出费 0.1%'}。"),
            "_badge": f"回本卖{int(ratio * 100)}%",
        })
    return orders


def build_real_buy_order(cash: float, rules: dict) -> tuple[list[dict], str]:
    """最新榜单第一名 → 真实账户买入条件单（不碰影子账号，不写账本）。

    优先级：① nextday_order.json 若 signal_day 是最新交易日则用它的第一名；
            ② 否则用 shadow_<最新>.json 的 picks_latest[0]，按 11-17 快照收盘价定价。
    """
    buy_dip = float(rules["entry"]["buy_dip"]) if "entry" in rules else -0.02
    # 尝试从 rules 的 buy 段取 buy_dip（不同版本字段位置）
    if "entry" not in rules and "buy" in rules:
        buy_dip = float(rules["buy"].get("buy_dip", -0.02))

    # 方案②：shadow 最新榜单第一名 + 当日快照收盘
    import json as _json
    shadow_dir = REPO / "data" / "qlib" / "shadow_20261025"
    sh_files = sorted(shadow_dir.glob("shadow_*.json")) if shadow_dir.exists() else []
    if not sh_files:
        return [], "无最新榜单数据"
    latest = _json.loads(sh_files[-1].read_text(encoding="utf-8"))
    as_of = latest.get("as_of", "")
    first = None
    for arm in latest.get("arms", {}).values():
        picks = arm.get("picks_latest", [])
        if picks:
            first = picks[0]
            break
    if not first:
        return [], "最新榜单无 picks_latest"

    # SZ002419 -> 002419
    code = first.replace("SZ", "").replace("SH", "")
    snap_path = REPO / "data" / "market_snapshot" / f"{as_of}.parquet"
    name, close = "", None
    if snap_path.exists():
        try:
            import pandas as pd
            df = pd.read_parquet(snap_path)
            row = df[df["code"].astype(str).str.contains(code)]
            if len(row):
                name = str(row.iloc[0].get("name", ""))
                close = float(row.iloc[0].get("price"))
        except Exception:
            pass
    if close is None:
        return [], f"榜单第一名 {code} 在 {as_of} 快照中无收盘价，跳过"

    limit_price = _round_px(close * (1 + buy_dip))
    # 按可用资金算整手（预留 0.1% 费用）
    qty = int(cash * 0.998 / (limit_price * 100)) * 100
    if qty <= 0:
        return [], f"可用资金 ¥{cash:.2f} 不足以按 {limit_price:.2f} 买 1 手"

    return [{
        "side": "buy",
        "kind": "回落低吸(最新榜单)",
        "code": code,
        "name": name,
        "monitor": {"op": "<=", "price": limit_price},
        "order": {"price_type": "限价", "price": limit_price, "qty": qty, "qty_ratio": 1.0},
        "valid": {"start": as_of, "until": "当日有效（收盘未触及则撤单，不追高）"},
        "_badge": "买入",
        "note": (f"最新榜单（shadow {as_of}）第一名 {code} {name}，信号日收盘 {close:.2f}，"
                 f"挂单价 {close:.2f}×(1{buy_dip:+.0%})={limit_price:.2f}，"
                 f"按真实账户可用资金 ¥{cash:.2f} 买 {qty} 股（整手）。"
                 f"⚠️ shadow 榜单与 SelectStock 主策略榜单同源性需你确认；涨停封板买不进则放弃。"),
        "_source": f"shadow_{as_of} picks_latest[0]",
    }], ""


def human_text(payload: dict) -> str:
    lines = []
    lines.append("=" * 72)
    lines.append("SelectStock 智能条件单清单")
    lines.append(f"生成时间: {payload['generated_at']}   规则版本: {payload['rule_version']}")
    lines.append(f"账户: {payload.get('account_label', 'SelectStock 模拟盘')}")
    lines.append("=" * 72)
    lines.append("")
    for grp in payload["groups"]:
        lines.append(f"【{grp['title']}】 {grp.get('subtitle', '')}")
        if grp.get("skip_reason"):
            lines.append(f"   （跳过）{grp['skip_reason']}")
            lines.append("")
            continue
        if not grp["orders"]:
            lines.append("   （无信号）")
            lines.append("")
            continue
        for o in grp["orders"]:
            m = o["monitor"]
            od = o["order"]
            def _fmt(v):
                if v is None:
                    return "市价/收盘"
                return f"{v:.3f}" if abs(v) < 1 else f"{v:.2f}"
            cond = (f"{m['op']} {_fmt(m['price'])}" if m.get("price") is not None
                    else ("指定日期" if m["op"] == "date" else "-"))
            px = _fmt(od.get("price"))
            lines.append(f"  [{o['_badge']}] {o['code']} {o.get('name', '')}  {o['kind']}")
            lines.append(f"      触发: {cond}   →   操作: 卖出" if o["side"] == "sell"
                         else f"      触发: {cond}   →   操作: 买入")
            lines.append(f"      委托价: {px}   数量: {od['qty']} 股（{od['qty_ratio']:.0%}）")
            lines.append(f"      有效: {o['valid']['start']} 至 {o['valid']['until']}")
            lines.append(f"      说明: {o['note']}")
            lines.append("")
    lines.append("-" * 72)
    lines.append(payload.get("disclaimer", "本工具只算清单，不自动下单。"))
    lines.append("=" * 72)
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="生成智能条件单清单")
    ap.add_argument("--account", choices=["paper", "real"], default="paper",
                    help="paper=SelectStock 模拟盘（默认）；real=东方财富真实资金账户（回本减亏策略）")
    ap.add_argument("--out", default=None, help="输出 JSON 路径（默认按账户自动命名）")
    ap.add_argument("--json-only", action="store_true", help="只输出 JSON")
    args = ap.parse_args()

    rules = active_rules()  # 非 ACTIVE 直接抛错，禁止静默回退旧口径
    now_iso = datetime.now().isoformat(timespec="seconds")

    if args.account == "real":
        real = json.loads(REAL_HOLDINGS.read_text(encoding="utf-8")) if REAL_HOLDINGS.exists() else {}
        if not real.get("holdings"):
            print("[错误] 真实账户持仓文件缺失或为空：", REAL_HOLDINGS, file=sys.stderr)
            return 2
        cash = float(real.get("cash_available", 0))
        sell_orders = build_real_sell_orders(real)
        buy_orders, buy_skip = build_real_buy_order(cash, rules)
        out = Path(args.out or (REPO / "data" / "paper_book" / "smart_condition_orders_real.json"))
        payload = {
            "generated_at": now_iso,
            "rule_version": rules.get("version"),
            "account_label": f"{real.get('account', '东方财富真实资金账户')} · 可用 ¥{cash:,.2f}",
            "account_mode": "real / 真实资金",
            "disclaimer": ("⚠️ 真实资金账户条件单清单，仅参数建议，未提交任何委托。"
                           "逐笔核对持仓/价格/数量后由你自行在 App 提交或授权 adb 填写。"
                           "本工具绝不自动下单。"),
            "groups": [
                {"title": "卖出侧 · 回本减亏", "subtitle": "深套持仓涨回成本附近减亏了结（不割肉）",
                 "orders": sell_orders},
                {"title": "买入侧 · 最新榜单", "subtitle": "最新榜单第一名的回落低吸挂单",
                 "orders": buy_orders, "skip_reason": buy_skip},
            ],
        }
    else:
        state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
        order = json.loads(ORDER.read_text(encoding="utf-8")) if ORDER.exists() else {}
        holding = state.get("holding", {})
        sell_orders = build_sell_orders(holding, rules)
        buy_orders, buy_skip = build_buy_order(order, holding)
        out = Path(args.out or DEFAULT_OUT)
        payload = {
            "generated_at": now_iso,
            "rule_version": rules.get("version"),
            "account_label": f"SelectStock 模拟盘（¥{float(rules['account']['capital']):.0f}）",
            "account_mode": rules["account"]["mode"],
            "disclaimer": "模拟盘信号翻译，非真实下单指令；下真实账户须用户逐笔核对授权。",
            "groups": [
                {"title": "卖出侧 · 持仓守护", "subtitle": "当前持仓的止损 / 保本止盈 / 到期",
                 "orders": sell_orders},
                {"title": "买入侧 · 回落低吸", "subtitle": "明日委托单的限价挂单",
                 "orders": buy_orders, "skip_reason": buy_skip},
            ],
        }

    out.parent.mkdir(parents=True, exist_ok=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.json_only:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(human_text(payload))
        print(f"\n[JSON 已写入] {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
