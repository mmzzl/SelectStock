"""scripts/paper_exit_planner.py — 盘中「先猜能到多少，再决定卖多少股」。

用户口径（2026-11-09 23:15 澄清，覆盖 22:55 那次的误解）：
    「具体卖多少」= 卖多少 **股**，不是成交价。
    盯盘时不能「看到什么价就卖」，要先算当前这笔上涨**还能走到哪个价位**
    （日内目标价 ceiling），再看现价在 [保本价, ceiling] 里吃到多少（progress），
    据此分批减仓：刚启动少卖、快到顶多卖、涨停封板（今日到顶）全清。
    「只要价格达到就算成交」是撮合规则，不变。

为什么是这个模型：短线不是「有浮盈就落袋」，是「把没走完的空间留给仓位」。
有浮盈只说明**可以开始卖**，不说明**该卖光**。天花板由三件事算出来：
  1. 硬顶 = 涨停价（封板 => 今天不可能再高 => progress=1 => 全清）；
  2. 这票的脾气 = 近 N 日平均日内振幅，减去今天已经走掉的振幅；
  3. 还能不能走 = 剩余交易时间 × 强度因子（量比 / 主动买占比 / 均价线 / 冲高回落）。

⚠️ 参数全部来自 `config/paper_book_rules.json` 的 `exit.sizing`，本文件不写死任何阈值。
改口径改 JSON，不要改这里。所有计算函数都是纯函数，snapshot 可注入，便于测试与复盘。

用法（盘中 watcher）：
    plan = build_exit_plan(quote, holding, rules, amp_pct=..., day=..., now=...)
    → 写进 data/paper_book/intraday/<date>.json 的 exit_plan
用法（18:10 结算）：
    paper_book.py --settle 读 exit_plan 执行部分卖出；没有就按收盘快照现算一次。
"""
from __future__ import annotations

from datetime import datetime, time as dtime


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def session_elapsed(t: dtime | None = None) -> float:
    """交易时段进度 [0,1]：09:30-11:30 + 13:00-15:00 = 240 分钟。"""
    t = t or datetime.now().time()
    mins = t.hour * 60 + t.minute + t.second / 60.0
    if mins <= 9 * 60 + 30:
        return 0.0
    if mins <= 11 * 60 + 30:
        return clamp((mins - (9 * 60 + 30)) / 240.0, 0.0, 1.0)
    if mins <= 13 * 60:
        return 0.5
    if mins <= 15 * 60:
        return clamp((120 + mins - 13 * 60) / 240.0, 0.0, 1.0)
    return 1.0


def strength_factor(q: dict, cfg: dict) -> tuple[float, dict]:
    """量能 / 买盘 / 均价线 / 冲高回落 → 剩余空间的放大或打折系数，并把依据带出来。"""
    s = cfg["strength"]
    vr = q.get("vol_ratio")
    vr = float(vr) if isinstance(vr, (int, float)) and vr > 0 else s["vol_ratio_neutral"]
    vol = clamp(vr / s["vol_ratio_neutral"], 0.4, s["vol_ratio_cap"])

    out_v, in_v = q.get("outer_volume"), q.get("inner_volume")
    if isinstance(out_v, (int, float)) and isinstance(in_v, (int, float)) and (out_v + in_v) > 0:
        buy_pressure = float(out_v) / (float(out_v) + float(in_v))
        pressure = 0.5 + buy_pressure   # 0.5(全卖) ~ 1.5(全买)
    else:
        buy_pressure, pressure = 0.5, 1.0

    price = float(q["price"])
    avg = q.get("avg_price")
    above_avg = bool(isinstance(avg, (int, float)) and avg > 0 and price >= avg)
    avg_mult = 1.0 if above_avg else s["below_avg_mult"]

    high = float(q.get("high") or price)
    low = float(q.get("low") or price)
    span = max(high - low, 0.0)
    prev_close = float(q.get("prev_close") or price)
    # 早盘 high≈low 时，分子分母都接近 0，会算出虚假的「冲高回落」；波动不足千分之五就不判
    if span <= 1e-6 or (prev_close > 0 and span / prev_close < 0.005):
        pullback, fading, fade_mult = 0.0, False, 1.0
    else:
        pullback = clamp((high - price) / span, 0.0, 1.0)   # 0=在最高点, 1=在最低点
        fading = pullback >= s["pullback_cut"]
        fade_mult = s["fade_mult"] if fading else 1.0

    factor = clamp(vol * pressure * avg_mult * fade_mult,
                   s["factor_min"], s["factor_max"])
    why = {"vol_ratio": round(vr, 3), "vol_factor": round(vol, 3),
           "buy_pressure": round(buy_pressure, 3), "pressure_factor": round(pressure, 3),
           "above_avg": above_avg, "avg_factor": avg_mult,
           "pullback": round(pullback, 3), "fading": fading, "fade_factor": fade_mult,
           "strength": round(factor, 3)}
    return factor, why


def estimate_ceiling(q: dict, amp_pct: float, cfg: dict,
                     *, elapsed: float | None = None) -> tuple[float, dict]:
    """猜「当前价格还能到多少」，返回 (目标价 ceiling, 计算依据)。"""
    price = float(q["price"])
    prev_close = float(q.get("prev_close") or price)
    high = float(q.get("high") or price)
    low = float(q.get("low") or price)
    limit_up = float(q.get("limit_up") or prev_close * 1.098)

    sealed = bool(q.get("at_limit_up")) or price >= limit_up - 0.005
    if sealed and cfg["sealed_full_exit"]:
        why = {"sealed_limit_up": True, "limit_up": round(limit_up, 4),
               "reason": "涨停封板：今日价格到顶，剩余空间=0，按涨停价全清（不赌隔日连板）"}
        return limit_up, why

    used = max(0.0, (high - low) / prev_close) if prev_close > 0 else 0.0
    left = max(0.0, amp_pct / 100.0 - used)
    elapsed = session_elapsed() if elapsed is None else float(elapsed)
    time_left = max(cfg["min_time_left"], 1.0 - clamp(elapsed, 0.0, 1.0))
    factor, sw = strength_factor(q, cfg)
    room = left * time_left * factor
    ceiling = min(limit_up, price * (1.0 + room))
    # 2026-11-27：剩余振幅用尽（left<=0）、未封板、且非冲高回落 => 目标价坍缩到现价。
    # 这不是「达成目标」，而是「没有可信上涨空间」；带出依据交给 build_exit_plan 决定持有。
    collapsed = bool(not sealed and left <= 1e-9 and not sw.get("fading", False))
    why = {
        "sealed_limit_up": bool(sealed),
        "limit_up": round(limit_up, 4),
        "amp_pct": round(amp_pct, 3), "used_amp_pct": round(used * 100, 3),
        "left_amp_pct": round(left * 100, 3), "elapsed": round(elapsed, 3),
        "time_left": round(time_left, 3), "strength": sw,
        "room_pct": round(room * 100, 3),
        "collapsed": collapsed,
        "reason": (f"剩余振幅 {left*100:.2f}% × 剩余时间 {time_left:.2f} × 强度 {factor:.2f} "
                   f"= 还能涨 {room*100:.2f}%"
                   + ("；剩余振幅用尽且非冲高回落，目标价坍缩=现价，按 collapse_hold 继续持有"
                      if collapsed else "")),
    }
    return ceiling, why


def target_cum_ratio(progress: float, ladder: list[dict]) -> float:
    """已兑现进度 → 累计应卖比例（阶梯，向上取整到档）。"""
    for step in ladder:
        if progress <= float(step["max_progress"]):
            return float(step["cum_ratio"])
    return float(ladder[-1]["cum_ratio"])


def round_lot_down(qty: float, lot: int) -> int:
    return int(max(0.0, qty) // lot) * lot


def build_exit_plan(q: dict, holding: dict, rules: dict, *, amp_pct: float,
                    sell_fee: float = 0.001, elapsed: float | None = None,
                    day: str | None = None) -> dict | None:
    """盘中一轮的完整决策。返回 None = 这一轮不卖；否则返回可落盘 / 可执行的 exit_plan。

    holding 需要：qty（当前剩余）、orig_qty（初始买入量，缺省用 qty）、sold_qty、
                  cost_basis、code。
    """
    cfg = rules["exit"]["sizing"]
    if not cfg.get("enabled", True):
        return None
    price = float(q.get("price") or q.get("last") or 0)
    if price <= 0:
        return None
    cost_basis = float(holding["cost_basis"])
    floor = cost_basis / (1.0 - sell_fee)
    if price < floor:
        return None                     # 还没到「比成本高」，不启动减仓

    # 注入盯盘字段，兼容 tencent.parse / market_snapshot / intraday 三种快照
    snap = dict(q)
    snap["price"] = price
    ceiling, why = estimate_ceiling(snap, amp_pct, cfg, elapsed=elapsed)
    # 2026-11-27 collapse_hold：目标价坍缩（left<=0、未封板、非冲高回落）意味着一个目标都没达成，
    # 不因分母趋零把 progress 误判成 1。参数从真源读，注入假规则必须跟着变。
    hold = cfg.get("collapse_hold") or {}
    if (hold.get("enabled", False) and why.get("collapsed")
            and not why.get("sealed_limit_up")):
        return None
    denom = ceiling - floor
    progress = 1.0 if denom <= 1e-9 else clamp((price - floor) / denom, 0.0, 1.0)
    cum = target_cum_ratio(progress, cfg["ladder"])

    lot = int(cfg["lot"])
    qty = int(holding["qty"])
    orig = int(holding.get("orig_qty") or qty)
    sold = int(holding.get("sold_qty") or (orig - qty))
    target_qty = round_lot_down(orig * cum, lot)
    sell_qty = max(0, min(qty, target_qty - sold))
    if cum >= 1.0:
        sell_qty = qty                  # 到顶/封板：剩余零股也一次清掉
    else:
        sell_qty = round_lot_down(sell_qty, lot)
    if sell_qty <= 0:
        return None

    return {
        "day": day,
        "code": str(holding["code"]),
        "price": round(price, 4),
        "breakeven": round(floor, 4),
        "ceiling": round(ceiling, 4),
        "progress": round(progress, 4),
        "target_cum_ratio": cum,
        "sell_qty": int(sell_qty),
        "remaining_qty": qty - int(sell_qty),
        "orig_qty": orig,
        "already_sold_qty": sold,
        "amp_pct": round(amp_pct, 3),
        "why": why,
        "rule_version": rules.get("version"),
        "computed_at": datetime.now().isoformat(timespec="seconds"),
    }


def recent_amplitude(code: str, day: str, rules: dict) -> float:
    """近 N 日平均日内振幅（百分数），用 qlib 日线；不足则回退到规则里的默认值。

    只取 day 之前的 bar，避免用「今天还没走完的振幅」去估「今天还能走多少」。
    """
    cfg = rules["exit"]["sizing"]
    lookback = int(cfg["amp_lookback"])
    fallback = float(cfg["default_amp_pct"])
    try:
        import pandas as pd
        from scripts import paper_book as pb
        start = (pd.Timestamp(day) - pd.Timedelta(days=lookback * 3 + 20)).strftime("%Y-%m-%d")
        df = pb.bars([code], start, day)
        if df is None or df.empty:
            return fallback
        df = df[df["date"] < day].sort_values("date").tail(lookback)
        if len(df) < 3:
            return fallback
        prev = df["close"].shift(1)
        amp = ((df["high"] - df["low"]) / prev).replace([float("inf"), float("-inf")], pd.NA)
        amp = pd.to_numeric(amp, errors="coerce").dropna()
        if amp.empty:
            return fallback
        return round(float(amp.mean() * 100), 4)
    except Exception:
        return fallback
