"""scripts/paper_book.py — 纸面实盘账本：一分钱不动，按**单票串行**的真钱口径记账。

存在的理由（2026-11-03）：选股/诊断/回测都有了，但缺一段「按真钱规则记账」的记录来回答
「能不能上实盘」。回测、影子台账、真钱口径三者的读数差了一个量级，矛盾解开之前，
唯一敢信的是一本逐日推进、有现金约束、有成交否决的账。

**⚠️ 现行口径的唯一真源是 `config/paper_book_rules.json`（version=2026-11-12）**：
下面 `active_rules()` / `build_parser()` 从那份 JSON 读默认参数，`config/inputs.conf` 的
18:10 段名与 `tests/test_paper_book_rules.py` 都与它对齐。改口径必须先改那份 JSON，
再跑 `pytest tests/test_paper_book_rules.py` 校验同步。
规则文件缺失 / 损坏 / 非 ACTIVE 时程序**直接报错退出，绝不静默回退到 2026-11-03 的旧口径
（止损 -8% / 无止盈）**。历史日志、回填流水、旧注释里的 -8% 都是历史记录，不得据此回改。

**用户口径（2026-11-03 11:34 拍板 / 2026-11-09 22:55 改出场）**：
- 本金 2.5 万；
- **每天最多买 1 只**（当日榜单第一名）；
- **卖出后才能买新的**——持仓期间就算出榜也不再买，一次只拿一只票；
- 2.5 万 ÷ 单只票，按整手（100 股）买满。

成交与成本：
- 名单收盘后才出 ⇒ 一律 **T+1 开盘价**建仓，不能按 T 收盘买；
  盘中建仓由 paper_watcher.py 09:15 挂限价单，**9:25 集合竞价按开盘价成交**
  （限价 >= 开盘价时拿更优价），成交价绝不取集合竞价过程中的瞬时虚拟价；
  开盘价高于限价则委托继续有效，盘中回落到限价才成交（口径见真源 execution 段）；
- 一字涨停（开盘 ≥ 昨收×1.098）⇒ 买不进，记**错过**，不假装买到；
- 停牌/缺 bar ⇒ pending，不按 0 入账；
- 佣金 0.05%（双边）+ 卖出印花税 0.05%。

**出场（2026-11-09 22:55 用户口径 + 23:15 澄清，三条线先到先算）**：
⚠️ 下面按「当日最低价 / 收盘价」判定的是 `plan_exit()` 的**日线口径**，
2026-11-12 05:45 起仅用于 18:10 兜底补算；正常卖出已改为盘中触价即落账。
- 止损 `--stop`（默认 **−5%**）：当日最低价 ≤ 买入价 ×0.95 ⇒ 按 min(收盘, 止损线) **全清**；
- **浮盈即卖**：盘中价格达到**保本价**（成本 ÷(1−卖出佣金−印花税)）说明「可以开始卖」，
  但不等于卖光。⚠️ **「具体卖多少」= 卖多少股，不是成交价**（23:15 用户明确否定 22:55 的误解）：
  盘中由 `paper_exit_planner.py` 先猜「当前价格还能到多少」（涨停硬顶 / 近 20 日振幅 −
  今日已走振幅 / 剩余交易时间 / 强度因子），再按已兑现进度分批减仓（25%→50%→75%→100%）。
  涨停封板 = 今日到顶 = 全清；刚启动只卖 1/4~1/2；冲高回落卖光。价格达到即成交，
  不模拟排队／封板／成交量否决。
- 最多持仓 `--hold`（默认 **10 个交易日**）：第 10 个持有交易日收盘 **全清**。
- **A 股 T+1**：买入当日不可卖出。watcher 的减仓盯盘从次一交易日起（买入当日只推
  holding_status 状态），本文件 `plan_exit()` 用 `sub.iloc[1:]` 跳过买入日已天然符合，
  不要在结算层再写第二份口径。口径见真源 `execution.t_plus_1`。
- 同一根 bar 的优先级：止损 > 浮盈即卖 > 到期（保守取「先亏后赚」，日线无法还原盘中先后）。

**减仓与落账（⚠️ 下面两句 2026-11-12 05:45 起已作废，历史内容保留勿复原）**：
「watcher 盘中每轮算 exit_plan 写进 intraday/<date>.json；18:10 --settle 读取执行，
缺失时用收盘快照按同一函数补算（不静默回退到见价全卖）」。
**现行口径**：用户选择「盘中触价即成交即推」——`paper_watcher.run_sell_round()` 调
`scripts/paper_exit_fill.execute_sell()` 立即写 `book.jsonl` / `state.json` 并推 `exit_filled`；
18:10 `--settle` 退化为**幂等复核 + 到期/异常兜底**（当天已有该票 sell 流水就跳过，绝
不重复卖），补算时才推 `settled`。口径见真源 `execution.intraday_fill`。
部分卖出后 `holding` 保留剩余股数与 `sold_qty`，只有全清才置 `holding=None`；
「卖出当日即空仓日」只在全清时成立。
`--sell-price` 是人工强制指定成交价（此时全清）；`--sell-qty` 可人工指定股数；
`--no-sizing` 关闭分批回到全清，仅供对照。

**止盈成交价**：优先盘中实时快照 / `intraday` 的 `sell_price` → `last` → 收盘价，
并夹在 [保本价, 当日最高价] 之间——既保证「比成本高才卖」，也不虚构当天没出现过的价格。

⚠️ 口径变更：`--report` 里 2026-11-09 之前落账的回填记录仍是旧口径（−8% / 无止盈）。
要按新口径整体重估，请备份后清空 book.jsonl 再跑 `--backfill-from`；不要混着读达标判据。

**交易策略推送（2026-11-10 起）**：`--settle` 落账后由 `scripts/paper_notify.py` 把结算
结果（出场原因 / 成交价 / 股数 / 盈亏 / 剩余仓位 / 现金）推到钉钉 `ding_ops`，按天幂等、
纯空仓不推、失败绝不阻断落账。渠道与事件白名单来自规则真源 `notification` 段；
**不要**改走 `notify_service.emit()`（策略表为空会静默不发，news_service 已踩过坑）。

用法：
    python3 scripts/paper_book.py --open        # 空仓则按最新榜单买入 1 只
    python3 scripts/paper_book.py --settle      # 推进持仓、止损/止盈/到期则卖出
    python3 scripts/paper_book.py --settle --sell-price 22.59   # 按盯盘指定价（如涨停价）卖出
    python3 scripts/paper_book.py --report      # 达标判定
    python3 scripts/paper_book.py --backfill-from 2026-10-08   # 历史回填验证口径

判据（全部达标才建议放资金）：日均期望>0、胜率>50%、最大回撤<10%、≥20 交易日且≥30 笔。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

BOOK_DIR = REPO / "data" / "paper_book"
BOOK = BOOK_DIR / "book.jsonl"
STATE = BOOK_DIR / "state.json"
EXIT_PLAN_DIR = BOOK_DIR / "exit_plans"   # watcher 盘中减仓决策（独立文件，避免被买入复盘覆盖）

CAPITAL = 25_000.0
LIMIT_UP = 1.098
LIMIT_DOWN = 0.902
SIDE_COST = 0.0005
STAMP_TAX = 0.0005
SELL_FEE = SIDE_COST + STAMP_TAX      # 卖出合计费率 0.1%（佣金 + 印花税）

# 现行交易规则的唯一真源。故意不设「读不到就用 -0.08 / 无止盈」这类兜底：
# 用户 2026-11-09 明确要求新口径不能被 2026-11-03 的旧规则盖回去。
RULES_PATH = REPO / "config" / "paper_book_rules.json"

from scripts import paper_exit_planner as planner  # noqa: E402  （盘中目标价 + 阶梯减仓）


def active_rules() -> dict:
    """读现行规则；文件缺失/损坏/非 ACTIVE 一律抛错，禁止静默回退旧口径。"""
    if not RULES_PATH.exists():
        raise FileNotFoundError(
            f"影子账号规则文件缺失：{RULES_PATH}（不得用记忆里的旧口径兜底）")
    try:
        r = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        raise ValueError(f"影子账号规则文件解析失败：{RULES_PATH}: {e}") from e
    if not isinstance(r, dict) or r.get("status") != "ACTIVE":
        raise ValueError(f"规则文件状态不是 ACTIVE：{RULES_PATH} -> {r.get('status') if isinstance(r, dict) else type(r)}")
    return r


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def read_book() -> list[dict]:
    if not BOOK.exists():
        return []
    return [json.loads(x) for x in BOOK.read_text(encoding="utf-8").splitlines() if x.strip()]


def append(rows: list[dict]) -> None:
    if not rows:
        return
    BOOK_DIR.mkdir(parents=True, exist_ok=True)
    with BOOK.open("a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def load_state() -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"cash": CAPITAL, "start_equity": CAPITAL, "started": now(), "holding": None}


def save_state(st: dict) -> None:
    BOOK_DIR.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def bars(codes: list[str], start: str, end: str) -> pd.DataFrame:
    from stock_selector_qlib import serving
    serving.init_qlib()
    from qlib.data import D
    syms = [f"{'SH' if c.startswith(('6', '5')) else 'SZ'}{c}" for c in codes]
    df = D.features(syms, ["$open", "$high", "$low", "$close"],
                    start_time=start, end_time=end)
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.reset_index()
    df["code"] = df["instrument"].str[2:]
    df["date"] = pd.to_datetime(df["datetime"]).dt.strftime("%Y-%m-%d")
    return df.rename(columns={"$open": "open", "$high": "high",
                              "$low": "low", "$close": "close"})


def breakeven_price(cost_basis: float) -> float:
    """卖出后真正不亏的价格：净额要覆盖含费成本 + 卖出佣金 + 印花税。

    net = qty * px * (1 - SELL_FEE)，要求 net >= qty * cost_basis。
    """
    return cost_basis / (1.0 - SELL_FEE)


def intraday_quote(day: str, code: str) -> dict:
    """读当日盯盘复盘；盯的是别的票 / 文件缺失 / 坏了都当作「没有盯盘数据」。"""
    p = BOOK_DIR / "intraday" / f"{day}.json"
    if not p.exists():
        return {}
    try:
        q = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(q, dict):
        return {}
    # 卖出决策可能与买入盯盘写在同一份复盘里；只要决策本身对得上这只票就放行
    ep = q.get("exit_plan")
    if isinstance(ep, dict) and str(ep.get("code")) == str(code):
        return q
    order = q.get("order") or {}
    if isinstance(order, dict) and order.get("code") and str(order["code"]) != str(code):
        return {}
    return q


def exit_plan_quote(day: str, code: str) -> dict:
    """读 watcher 盘中写的减仓决策；股票不匹配 / 文件坏了都当作没有。"""
    p = EXIT_PLAN_DIR / f"{day}.json"
    if not p.exists():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(d, dict) or str(d.get("code")) != str(code):
        return {}
    plan = d.get("exit_plan")
    return plan if isinstance(plan, dict) else {}


def watched_sell_price(day: str, code: str, fallback: float,
                       quotes: dict | None = None) -> float:
    """成交价：盘中决策价 > sell_price > last > 当日收盘价。

    这是「按哪个价成交」，不是「卖多少股」（后者见 resolve_exit_plan）。
    quotes 供测试注入 {day: {...}}；None 表示读磁盘。
    """
    if quotes is not None:
        q = quotes.get(day, {})
        for key in ("sell_price", "last"):
            v = q.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                return float(v)
        return float(fallback)
    ep = exit_plan_quote(day, code)
    px = ep.get("price")
    if isinstance(px, (int, float)) and not isinstance(px, bool) and px > 0:
        return float(px)
    q = intraday_quote(day, code)
    for key in ("sell_price", "last"):
        v = q.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return float(v)
    return float(fallback)


def net_return_pct(px: float, cost_basis: float) -> float:
    """净收益率：扣卖出佣金 + 印花税之后，相对含费成本的收益。"""
    return round((px * (1.0 - SELL_FEE) / cost_basis - 1.0) * 100, 3)


def closing_snapshot(day: str, code: str, bdf: pd.DataFrame, px: float) -> dict:
    """收盘快照：优先 data/market_snapshot/<day>.parquet（有量比/主动买卖/均价线/涨停标记），
    缺失时用日线拼最小快照。只用于 watcher 没写 exit_plan 时补算，绝不静默改成「见价全卖」。
    """
    p = REPO / "data" / "market_snapshot" / f"{day}.parquet"
    if p.exists():
        try:
            df = pd.read_parquet(p)
            hit = df[df["code"].astype(str) == str(code)]
            if len(hit):
                row = {}
                for k, v in hit.iloc[0].to_dict().items():
                    row[k] = None if pd.isna(v) else (v.item() if hasattr(v, "item") else v)
                row["price"] = px
                return row
        except Exception:
            pass
    sub = bdf[bdf["date"] <= day].sort_values("date")
    if sub.empty:
        return {}
    cur = sub.iloc[-1]
    prev = float(sub.iloc[-2]["close"]) if len(sub) > 1 else float(cur["close"])
    return {"price": px, "prev_close": prev,
            "high": float(cur["high"]), "low": float(cur["low"]),
            "limit_up": round(prev * LIMIT_UP, 2),
            "at_limit_up": px >= prev * LIMIT_UP - 0.005}


def resolve_exit_plan(day: str, code: str, h: dict, px: float,
                      bdf: pd.DataFrame, rules: dict) -> dict | None:
    """取「卖多少股」的盘中决策：watcher 写的 exit_plan 优先，缺失按收盘快照用同一函数补算。"""
    cfg = rules["exit"]["sizing"]
    if not cfg.get("enabled", True):
        return None
    plan = exit_plan_quote(day, code)
    if not plan:
        plan = intraday_quote(day, code).get("exit_plan")   # 兼容手工写进复盘文件的计划
    if isinstance(plan, dict) and int(plan.get("sell_qty") or 0) > 0:
        out = dict(plan)
        out["source"] = "watcher 盘中决策"
        return out
    snap = closing_snapshot(day, code, bdf, px)
    if not snap:
        return None
    amp = planner.recent_amplitude(code, day, rules)
    out = planner.build_exit_plan(snap, h, rules, amp_pct=amp,
                                  sell_fee=SELL_FEE, elapsed=1.0, day=day)
    if out is not None:
        out["source"] = "close/snapshot 补算（今日空间视为走完）"
    return out


def plan_exit(sub: pd.DataFrame, entry: float, stop: float, hold: int,
              *, cost_basis: float | None = None, take_profit: bool = True,
              quotes: dict | None = None, sell_price: float | None = None,
              after_day: str | None = None):
    """从买入日之后逐日走，返回 (出场行, 原因, 成交价) 或 (None, None, None)。

    优先级（同一根 bar）：止损 > 浮盈即卖 > 到期。
    - 止损：最低价 <= entry*(1+stop) ⇒ min(收盘, 止损线)；
    - 浮盈即卖：最高价 >= 保本价 ⇒ 按盯盘价成交，**价格达到就算成交**
      （不判一字涨停/封板/成交量，涨停价也照成交）；
    - 到期：第 hold 个持有交易日按收盘价成交。
    sell_price 显式指定成交价时只对浮盈即卖生效，并夹在 [保本价, 当日最高价]。
    quotes 传 {} 可强制「无盯盘数据」，用于回填与测试。
    after_day：跳过该日及之前的 bar（部分卖出后避免同一天重复减仓），但持有天数
              仍按完整序列计数，到期判定不受影响。
    """
    floor = breakeven_price(cost_basis if cost_basis is not None else entry)
    holds = sub.iloc[1:]
    for i, (_, b) in enumerate(holds.iterrows()):
        day = str(b["date"])
        if after_day and day <= after_day:
            continue
        code = str(b.get("code", ""))
        hi, lo, close = float(b["high"]), float(b["low"]), float(b["close"])
        # 1) 止损（保守：同一天既破止损又摸到止盈，按「先亏」算）
        if lo <= entry * (1 + stop):
            return b, "止损", min(close, entry * (1 + stop))
        # 2) 浮盈即卖
        if take_profit and hi >= floor:
            px = (float(sell_price) if sell_price is not None
                  else watched_sell_price(day, code, close, quotes))
            return b, "止盈", min(max(px, floor), hi)
        # 3) 到期
        if i + 1 >= hold:
            return b, "到期", close
    return None, None, None


def do_buy(st: dict, code: str, name: str, signal_day: str, buy_day: str,
           price: float, reason_note: str = "") -> dict | None:
    """按 2.5 万买满整手；买不进返回 None。"""
    qty = int(st["cash"] // (price * 100)) * 100
    if qty <= 0:
        return None
    amt = qty * price
    fee = amt * SIDE_COST
    st["cash"] -= amt + fee
    st["holding"] = {"code": code, "name": name, "qty": qty, "orig_qty": qty,
                     "sold_qty": 0, "entry": price,
                     "cost_basis": round((amt + fee) / qty, 4), "buy_date": buy_day,
                     "signal_day": signal_day}
    return {"kind": "buy", "ts": now(), "signal_day": signal_day, "date": buy_day,
            "code": code, "name": name, "qty": qty, "price": round(price, 3),
            "fee": round(fee, 2), "cost_basis": st["holding"]["cost_basis"],
            "note": reason_note}


def build_parser(rules: dict | None = None) -> argparse.ArgumentParser:
    """默认参数一律取自 config/paper_book_rules.json，避免代码里另写一份口径。

    rules 参数供测试注入假规则，验证「默认值确实跟着规则文件走」而不是硬编码。
    """
    r = rules if rules is not None else active_rules()
    ex = r["exit"]
    ap = argparse.ArgumentParser()
    ap.add_argument("--open", action="store_true")
    ap.add_argument("--settle", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--backfill-from", default=None)
    ap.add_argument("--stop", type=float, default=float(ex["stop_pct"]),
                    help=f"止损线（相对买入价，小数；现行口径 {float(ex['stop_pct']) * 100:g}%%）")
    ap.add_argument("--hold", type=int, default=int(ex["max_hold_trading_days"]),
                    help=f"最多持仓的交易日数（现行口径 {int(ex['max_hold_trading_days'])}）")
    ap.add_argument("--no-take-profit", action="store_true",
                    default=not bool(ex["take_profit"]["enabled"]),
                    help="关闭「浮盈即卖」，只留止损/到期（旧口径对照用）")
    ap.add_argument("--sell-price", type=float, default=None,
                    help="人工强制指定成交价（仅 --settle 生效；指定价时按旧行为全清）")
    ap.add_argument("--sell-qty", type=int, default=None,
                    help="人工指定本次卖出股数（默认由盘中 exit_plan 决定）")
    ap.add_argument("--no-sizing", action="store_true",
                    default=not bool(r["exit"]["sizing"].get("enabled", True)),
                    help="关闭分批减仓，回到「有浮盈就全清」（对照用，勿用于日常）")
    ap.add_argument("--sell-note", default=None,
                    help="本次卖出的备注，写进流水便于追溯")
    return ap


def main() -> int:
    args = build_parser().parse_args()

    st = load_state()

    # ---------------------------------------------------------------- 回填验证
    if args.backfill_from:
        pred = pd.read_parquet(REPO / "data/qlib/pred_batchH_r2.parquet")
        pred["datetime"] = pd.to_datetime(pred["datetime"])
        pred = pred[pred["datetime"] >= args.backfill_from]
        insts = sorted(pred["instrument"].unique())
        bdf = bars([i[2:] for i in insts], args.backfill_from, "2030-01-01")
        days = sorted(bdf["date"].unique())
        out = []
        cash, holding = CAPITAL, None
        for day, g in pred.groupby("datetime"):
            ds = day.strftime("%Y-%m-%d")
            later = [d for d in days if d > ds]
            if not later:
                continue
            bd = later[0]
            # 先看要不要卖（持仓已满 hold 或触发止损）
            if holding:
                sub = bdf[(bdf["code"] == holding["code"]) & (bdf["date"] >= holding["buy_date"])]
                sub = sub.sort_values("date")
                # 回填是历史验证：不读今天的盯盘文件，强制「无盯盘数据」回退收盘价
                ex, reason, px = plan_exit(
                    sub, holding["entry"], args.stop, args.hold,
                    cost_basis=holding["cost_basis"],
                    take_profit=not args.no_take_profit, quotes={})
                if ex is not None:
                    gross = holding["qty"] * px
                    net = gross - gross * SELL_FEE
                    out.append({"kind": "sell", "date": ex["date"], "code": holding["code"],
                                "qty": holding["qty"], "price": round(px, 3),
                                "reason": reason,
                                "ret_pct": net_return_pct(px, holding["cost_basis"]),
                                "realized": round(net - holding["qty"] * holding["cost_basis"], 2),
                                "signal_day": holding["signal_day"]})
                    cash += net
                    holding = None
            # 空仓才能买，每天只买第一名
            if holding is None:
                top = g.nlargest(1, "score").iloc[0]
                c = top["instrument"][2:]
                sub = bdf[(bdf["code"] == c) & (bdf["date"] >= bd)].sort_values("date")
                pcs = bdf[(bdf["code"] == c) & (bdf["date"] == ds)]["close"]
                if len(sub) < 2 or pcs.empty:
                    continue
                o = float(sub["open"].iloc[0])
                if o >= float(pcs.iloc[0]) * LIMIT_UP:
                    out.append({"kind": "skip", "date": bd, "code": c, "why": "一字涨停买不进"})
                    continue
                qty = int(cash // (o * 100)) * 100
                if qty <= 0:
                    continue
                amt = qty * o
                cash -= amt + amt * SIDE_COST
                holding = {"code": c, "qty": qty, "entry": o,
                           "cost_basis": round((amt + amt * SIDE_COST) / qty, 4),
                           "buy_date": bd, "signal_day": ds}
                out.append({"kind": "buy", "signal_day": ds, "date": bd, "code": c, "qty": qty,
                            "price": round(o, 3), "cost_basis": holding["cost_basis"],
                            "note": "单票串行回填"})
        append(out)
        n = sum(1 for r in out if r["kind"] == "sell")
        print(f"[回填] 自 {args.backfill_from}：成交 {sum(1 for r in out if r['kind']=='buy')} 笔、"
              f"平仓 {n} 笔、错过 {sum(1 for r in out if r['kind']=='skip')} 笔")
        return 0

    # ---------------------------------------------------------------- 开仓
    if args.open:
        if st.get("holding"):
            h = st["holding"]
            print(f"[开仓] 已持有 {h['code']}（{h['buy_date']} 买入），卖出后才能买新的")
            return 0
        # 与 8003 线上服务同一套模型/票池，防止静默回退到老臂打出另一个榜（2026-11-03）
        from stock_selector_qlib import online_env
        online_env.apply()
        from stock_selector_qlib import serving
        rows = serving.day_ranking()
        if not rows:
            print("[开仓] 榜单为空")
            return 0
        pick = rows[0]
        signal_day = pick["date"]
        # 榜单日 = 当日（收盘后打分）。买点 = 榜单日的**下一个交易日开盘**。
        # 18:10 跑时当日 K 线可能还没落库（build_kline_features 18:00 起，几万只要跑一阵），
        # 所以「还没行情」不能当成「等 T+1」直接跳过——那样当天永远不成交。
        # 正确做法：有下一个交易日就用它的开盘价成交；还没有就记 pending，等下次运行
        # （同一 signal_day 的 pending 不会重复下单，因为 state 里没有 holding 且 book 里没这笔）。
        bdf = bars([pick["code"]], signal_day, "2030-01-01")
        later = sorted(d for d in bdf["date"].unique() if d > signal_day)
        if not later:
            # 当日线未到：若 book 里还没有这个 signal_day 的开仓记录，写一条 pending 便于页面显示
            done = {r.get("signal_day") for r in read_book() if r.get("kind") in ("buy", "skip")}
            if signal_day not in done:
                append([{"kind": "pending", "ts": now(), "date": signal_day,
                         "code": pick["code"], "why": "等待次日开盘价（日线未落库）"}])
            print(f"[开仓] {signal_day} 榜单第一 {pick['code']}：次日行情还没到，等下一轮")
            return 0
        buy_day = later[0]
        row = bdf[bdf["date"] == buy_day].iloc[0]
        prev = bdf[bdf["date"] == signal_day]
        o = float(row["open"])
        if not pd.isna(prev["close"].iloc[0]) and o >= float(prev["close"].iloc[0]) * LIMIT_UP:
            append([{"kind": "skip", "ts": now(), "date": buy_day, "code": pick["code"],
                     "why": "一字涨停买不进"}])
            print(f"[开仓] {pick['code']} 一字涨停开 {o:.2f}，买不进")
            return 0
        rec = do_buy(st, pick["code"], "", signal_day, buy_day, o, "榜单第一名")
        if rec is None:
            print(f"[开仓] 现金 {st['cash']:,.0f} 不够一手 {o:.2f}")
            return 0
        append([rec])
        save_state(st)
        print(f"[开仓] {signal_day} 榜单第一 {pick['code']} → {buy_day} 开盘 {o:.2f} "
              f"买 {rec['qty']} 股，剩现金 {st['cash']:,.0f}")
        return 0

    # ---------------------------------------------------------------- 结算
    if args.settle:
        h = st.get("holding")
        if not h:
            print("[结算] 空仓")
            return 0
        rules = active_rules()
        # 2026-11-12 05:45 起：盘中触价即落账，18:10 退化为幂等复核 + 到期/异常兜底。
        # 当天该票已有任何 sell 流水就跳过，绝不重复卖（execution.intraday_fill）。
        from scripts import paper_exit_fill as exit_fill
        if exit_fill.already_filled_today(read_book(), now()[:10], h["code"]):
            print(f"[结算] {h['code']} {now()[:10]} 已有盘中成交，幂等跳过（不重复卖）")
            return 0
        floor = breakeven_price(h["cost_basis"])
        if args.sell_price is not None and args.sell_price < floor:
            print(f"[结算] 拒绝：指定价 {args.sell_price:.2f} 低于保本价 {floor:.4f}"
                  f"（口径是「比成本高才卖」）")
            return 0
        bdf = bars([h["code"]], h["buy_date"], "2030-01-01")
        bdf = bdf[(bdf["code"] == h["code"]) & (bdf["date"] >= h["buy_date"])].sort_values("date")
        ex, reason, px = plan_exit(
            bdf, h["entry"], args.stop, args.hold,
            cost_basis=h["cost_basis"], take_profit=not args.no_take_profit,
            sell_price=args.sell_price, after_day=h.get("last_exit_day"))
        if ex is None:
            print(f"[结算] {h['code']} 仍持有（买入 {h['buy_date']}，"
                  f"未到止损 -{abs(args.stop)*100:.0f}% / 保本价 {floor:.2f} / {args.hold} 日到期）")
            return 0
        day = str(ex["date"])
        qty_total = int(h["qty"])
        orig = int(h.get("orig_qty") or qty_total)
        sold_before = int(h.get("sold_qty") or (orig - qty_total))

        # 「具体卖多少」= 股数：止损 / 到期 / 人工指定价 / --no-sizing 全清，
        # 其余按盘中算出的 exit_plan 分批减仓。没有决策时用收盘快照补算，不静默见价全卖。
        plan = None
        if reason == "止盈" and args.sell_price is None and not args.no_sizing:
            plan = resolve_exit_plan(day, h["code"], h, px, bdf, rules)
        if args.sell_qty is not None:
            sell_qty = max(0, min(qty_total, int(args.sell_qty)))
            plan = None
        elif plan and int(plan.get("sell_qty") or 0) > 0:
            sell_qty = max(0, min(qty_total, int(plan["sell_qty"])))
        else:
            sell_qty = qty_total
        if sell_qty <= 0:
            print(f"[结算] {h['code']} 本轮计算出 0 股，不卖（保留 {qty_total} 股）")
            return 0

        # 落账格式只有一份：scripts/paper_exit_fill.execute_sell（watcher 与结算共用）
        rec = exit_fill.execute_sell(
            st, h, qty=sell_qty, price=px, reason=reason, day=day, rules=rules,
            plan=plan, note=args.sell_note, source="settle_fallback")
        append([rec])
        realized = rec["realized"]
        tail = ("已清仓" if rec["remaining_qty"] <= 0
                else f"剩余 {rec['remaining_qty']} 股（累计已卖 {rec['sold_qty']}/{orig}）")
        save_state(st)
        print(f"[结算] {h['code']} {reason} @ {px:.2f}（{day}，保本 {floor:.2f}）"
              f"卖 {sell_qty} 股，盈亏 {realized:+,.0f}，{tail}，现金 {st['cash']:,.0f}")
        # 交易策略推送：仅在 18:10 兜底落账时推（盘中成交已即时推 exit_filled）
        from scripts import paper_notify
        paper_notify.emit("settled", {
            "code": h["code"], "name": h.get("name", ""), "reason": reason, "day": day,
            "price": px, "qty": sell_qty, "realized": realized,
            "remaining_qty": qty_total - sell_qty, "cash": st["cash"],
            "source": "settle_fallback",
        }, rules=rules, dedupe_key=f"{day}:{h['code']}:{reason}:{sell_qty}")
        return 0

    # ---------------------------------------------------------------- 报告
    book = read_book()
    # 作废行只留审计痕迹，不能进收益统计（11-12 601188 的 3.86 假止损 -3010）。
    sells = [r for r in book if r.get("kind") == "sell" and not r.get("voided")]
    skips = [r for r in book if r.get("kind") == "skip"]
    if not sells:
        print(f"还没有已平仓交易（跳过 {len(skips)} 笔）")
        return 0
    df = pd.DataFrame(sells)
    by_day = df.groupby("date")["ret_pct"].mean()
    equity = CAPITAL + df["realized"].cumsum()
    dd = ((equity - equity.cummax()) / equity.cummax()).min() * 100
    win = (df["ret_pct"] > 0).mean() * 100
    print(f"\n=== 纸面账本 · 单票串行（本金 {CAPITAL:,.0f}）===")
    r = active_rules()
    ex = r["exit"]
    sz = r["exit"]["sizing"]
    ladder = "/".join(f"{int(s['cum_ratio'] * 100):g}%" for s in sz["ladder"])
    rev = f"（revision {r['revision']}）" if r.get("revision") else ""
    print(f"现行口径 {r['version']}{rev}（唯一真源 config/paper_book_rules.json）："
          f"止损 {ex['stop_pct'] * 100:g}% / 达到保本价按盘中目标价分批减仓"
          f"{'（阶梯 ' + ladder + '）' if sz.get('enabled') else '（分批已关闭：全清）'}"
          f" / 最多持仓 {ex['max_hold_trading_days']} 交易日"
          + (" / 卖出后可从观察池接续买入 1 只"
             if (r.get("entry", {}).get("reentry_after_sell") or {}).get("enabled") else ""))
    print("注意：口径变更前落账的回填记录仍是旧口径（-8% / 无止盈），混用会影响达标判定")
    print(f"已平仓 {len(df)} 笔 / {df['date'].nunique()} 个交易日　跳过 {len(skips)} 笔")
    print(f"单笔期望 {df['ret_pct'].mean():+.3f}%　日均期望 {by_day.mean():+.3f}%　"
          f"中位 {df['ret_pct'].median():+.3f}%")
    print(f"胜率 {win:.1f}%　最大回撤 {dd:.2f}%　累计已实现 ¥{df['realized'].sum():+,.0f}")
    print(f"期末权益 ¥{equity.iloc[-1]:,.0f}（{(equity.iloc[-1] / CAPITAL - 1) * 100:+.2f}%）")
    checks = [("日均期望 > 0", by_day.mean() > 0, f"{by_day.mean():+.3f}%"),
              ("胜率 > 50%", win > 50, f"{win:.1f}%"),
              ("最大回撤 < 10%", dd > -10, f"{dd:.2f}%"),
              ("≥20 交易日 & ≥30 笔", df["date"].nunique() >= 20 and len(df) >= 30,
               f"{df['date'].nunique()}日/{len(df)}笔")]
    print("\n达标判定：")
    for name, ok, val in checks:
        print(f"  {'✅' if ok else '❌'} {name:<20} {val}")
    print(f"\n结论：{'全部达标，可以小仓位试水' if all(c[1] for c in checks) else '未达标，继续纸面观察'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
