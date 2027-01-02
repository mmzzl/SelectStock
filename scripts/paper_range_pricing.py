"""scripts/paper_range_pricing.py — 概率区间动态挂单（纯函数 + 取数隔离）。

用户口径（2026-12-16 四次确认，见 config/paper_book_rules.json 的 range_pricing）：
    不再用固定 -2% 低吸价、也不再卖出单点目标价按现价成交。
    改为用「当日分钟分时 + 历史 5m 分布 + 量能强度 + 剩余时间」估出
    今日最低点/最高点的一组概率分位（P10~P90），再决定挂在哪、挂多少、何时撤。
    - 不是随机猜：每个因子都是可观测量，同输入必得同输出（纯函数、可复现、可测试）。
    - 买入：挂低点分布的保守分位（P25，价更优）；15 分钟超时或价格明显移动 → 撤旧挂新。
    - 卖出：按高点分布 P90/P75/P50 分三档挂限价单 + 14:57 触价兜底；止损口径不变。

2027-01-02 修订（复盘 12 月后用户确认）：
    - 重挂次数上限 max_rehangs_per_day 真正生效：should_rehang 先判次数，满 8 次冻结挂单价。
    - 止盈分档 14:57 兜底加保本闸（require_breakeven）：现价 < 保本价 → 不卖、继续持有。
      见 fallback_breakeven / breakeven_gate（不要另写一份公式）。

⚠️ 参数全部来自 `config/paper_book_rules.json` 的 `range_pricing`，本文件不写死
分位数、超时分钟数、保守偏移或档位。所有估计函数为纯函数，行情/历史数据由调用方
注入；取数函数 fetch_* 单独隔离，便于防漂移测试注入假规则/假数据。

不写账本、不改 state.json / book.jsonl：挂单状态由 watcher 写独立 range_*_state.json。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
RULES_PATH = REPO / "config" / "paper_book_rules.json"


def active_rules() -> dict:
    from scripts.paper_book import active_rules as _active
    return _active()


def cfg(rules: dict | None = None) -> dict:
    r = rules if rules is not None else active_rules()
    c = r.get("range_pricing")
    if not c or not c.get("enabled"):
        raise ValueError("规则真源缺 range_pricing 或未启用，拒绝按旧口径静默挂单")
    return c


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def r2(x: float) -> float:
    return round(float(x), 2)


# ---------------------------------------------------------------------------
# 纯函数：分时序列解析
# ---------------------------------------------------------------------------
def parse_minute_series(payload: dict, sym: str) -> list[dict]:
    """解析腾讯 minute/query 的 JSON，返回 [{minute:'HHMM', price, cum_volume}]。

    payload 结构：data.<sym>.data.data = ['0930 29.50 120', '0931 29.55 300', ...]
    逐行拆 3 段：时间 / 价格 / 累计成交量。价格非法或 <=0 的行跳过。
    纯函数：只吃字典，不取网络。
    """
    try:
        rows = payload["data"][sym]["data"]["data"]
    except (KeyError, TypeError):
        return []
    out: list[dict] = []
    for line in rows or []:
        parts = str(line).split()
        if len(parts) < 2:
            continue
        minute = parts[0]
        try:
            price = float(parts[1])
        except (ValueError, TypeError):
            continue
        if price <= 0:
            continue
        try:
            cum = float(parts[2]) if len(parts) > 2 else 0.0
        except (ValueError, TypeError):
            cum = 0.0
        out.append({"minute": minute, "price": price, "cum_volume": cum})
    return out


def series_extremes(series: list[dict]) -> dict:
    """当日分时已见的最高/最低/最新价（纯函数）。空序列返回 None。"""
    if not series:
        return {"high": None, "low": None, "last": None}
    prices = [p["price"] for p in series]
    return {"high": max(prices), "low": min(prices), "last": prices[-1]}


# ---------------------------------------------------------------------------
# 纯函数：历史 5m 分位标定
# ---------------------------------------------------------------------------
def percentile(values: list[float], q: float) -> float | None:
    """线性插值分位数 q∈[0,1]；空返回 None。纯函数。"""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    pos = clamp(q, 0.0, 1.0) * (len(vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(vals) - 1)
    frac = pos - lo
    return vals[lo] * (1 - frac) + vals[hi] * frac


def daily_extremes_from_bars(bars: list[dict]) -> tuple[list[float], list[float]]:
    """把 5m bars 按日聚合，返回 (每日 low/prev_close-1, 每日 high/prev_close-1)。

    bars: [{date:'YYYY-MM-DD HH:MM', high, low, close, ...}]，须按时间递增。
    纯函数：prev_close 取上一交易日的日 close（当日最后一根 5m 的 close）。
    """
    by_day: dict[str, dict] = {}
    order: list[str] = []
    for b in bars:
        day = str(b.get("date") or "")[:10]
        if not day:
            continue
        try:
            hi, lo, cl = float(b["high"]), float(b["low"]), float(b["close"])
        except (KeyError, ValueError, TypeError):
            continue
        if hi <= 0 or lo <= 0 or cl <= 0:
            continue
        if day not in by_day:
            by_day[day] = {"high": hi, "low": lo, "close": cl}
            order.append(day)
        else:
            d = by_day[day]
            d["high"] = max(d["high"], hi)
            d["low"] = min(d["low"], lo)
            d["close"] = cl
    lows: list[float] = []
    highs: list[float] = []
    prev_close: float | None = None
    for day in order:
        if prev_close and prev_close > 0:
            lows.append(by_day[day]["low"] / prev_close - 1.0)
            highs.append(by_day[day]["high"] / prev_close - 1.0)
        prev_close = by_day[day]["close"]
    return lows, highs


def hist_range_quantiles(bars: list[dict], conf: dict) -> dict:
    """用历史 5m bars 标定日内低点/高点相对昨收的分位。纯函数。

    返回 {low_q:{q:跌幅(负)}, high_q:{q:涨幅(正)}, n_days, source}。
    样本不足 min_samples 时用 conf.fallback_amp_pct 造对称分布兜底。
    """
    p = conf["interval"]
    qs = [float(x) for x in p["quantiles"]]
    lows, highs = daily_extremes_from_bars(bars)
    n = len(lows)
    min_n = int(p["min_samples"])
    if n < min_n:
        amp = float(p["fallback_amp_pct"]) / 100.0
        lows = [-amp * k / 4 for k in range(1, 5)]
        highs = [amp * k / 4 for k in range(1, 5)]
        return {
            "low_q": {str(q): percentile(lows, q) for q in qs},
            "high_q": {str(q): percentile(highs, q) for q in qs},
            "n_days": n, "source": "fallback_amp",
        }
    return {
        "low_q": {str(q): percentile(lows, q) for q in qs},
        "high_q": {str(q): percentile(highs, q) for q in qs},
        "n_days": n, "source": "hist_5m",
    }


# ---------------------------------------------------------------------------
# 纯函数：估计今日高低点概率区间
# ---------------------------------------------------------------------------
def estimate_range(quote: dict, series: list[dict], hist: dict, rules: dict,
                   *, elapsed: float | None = None) -> dict:
    """估今日最低/最高点的概率分位价格。纯函数（quote/series/hist 全注入）。

    quote 需含：prev_close（=盯盘日昨收）、price、limit_up、limit_down。
    hist 为 hist_range_quantiles 输出。elapsed 为交易时段进度 [0,1]，缺省用时钟。
    返回 {low_px:{q:价}, high_px:{q:价}, bins, why}。
    """
    from scripts import paper_exit_planner as planner

    c = cfg(rules)
    p = c["interval"]
    qs = [float(x) for x in p["quantiles"]]
    pc = float(quote["prev_close"])
    if pc <= 0:
        raise ValueError("prev_close 必须为正，无法估计概率区间")
    lu = float(quote.get("limit_up") or pc * 1.098)
    ld = float(quote.get("limit_down") or pc * 0.902)
    price = float(quote.get("price") or 0) or pc   # 快照缺价时退回昨收，绝不把 None 传下去

    ext = series_extremes(series)
    seen_low = ext["low"] if ext["low"] else float(quote.get("low") or price)
    seen_high = ext["high"] if ext["high"] else float(quote.get("high") or price)
    # 已走幅度（相对昨收，负数=跌破）
    seen_low_dip = min(0.0, seen_low / pc - 1.0)
    seen_high_rip = max(0.0, seen_high / pc - 1.0)

    elapsed = planner.session_elapsed() if elapsed is None else clamp(float(elapsed), 0.0, 1.0)
    time_left = max(0.05, 1.0 - elapsed)          # 剩余时间比例（尾盘留 5% 下限）
    snap = dict(quote)
    snap.setdefault("high", seen_high)
    snap.setdefault("low", seen_low)
    factor, sw = planner.strength_factor(snap, rules["exit"]["sizing"])

    low_px: dict[str, float] = {}
    high_px: dict[str, float] = {}
    for q in qs:
        k = str(q)
        hist_low = float(hist["low_q"].get(k, -0.03))   # 历史该分位跌幅（负）
        hist_high = float(hist["high_q"].get(k, 0.03))  # 历史该分位涨幅（正）
        # 潜在下探/上冲幅度 = 历史分位 × 强度 × 剩余时间（剩余越少越向已见极值收敛）
        potential_dip = hist_low * factor * time_left
        potential_rip = hist_high * factor * time_left
        # 今日最低：受到已见低点约束（已见低点是当日下界），且不得比潜在下探更低太多
        low_pct = clamp(min(hist_low, seen_low_dip, potential_dip), ld / pc - 1.0, 0.0)
        # 今日最高：受到已见高点约束，且不得比潜在上冲更高太多
        high_pct = clamp(max(hist_high, seen_high_rip, potential_rip), 0.0, lu / pc - 1.0)
        low_px[k] = r2(clamp(pc * (1 + low_pct), ld, price))
        high_px[k] = r2(clamp(pc * (1 + high_pct), price, lu))

    why = {
        "prev_close": r2(pc), "price": r2(price),
        "seen_low": r2(seen_low), "seen_high": r2(seen_high),
        "seen_low_dip_pct": round(seen_low_dip * 100, 3),
        "seen_high_rip_pct": round(seen_high_rip * 100, 3),
        "elapsed": round(elapsed, 3), "time_left": round(time_left, 3),
        "strength": sw.get("strength"), "strength_why": sw,
        "hist_source": hist.get("source"), "hist_n_days": hist.get("n_days"),
        "limit_up": r2(lu), "limit_down": r2(ld),
        "note": "分位价 = 历史分位 × 强度 × 剩余时间，受已见高低点与涨跌停钳制；早盘宽、尾盘收敛。",
    }
    return {"low_px": low_px, "high_px": high_px, "quantiles": qs, "why": why}


# ---------------------------------------------------------------------------
# 纯函数：保守分位选价 / 分档 / 重挂判定
# ---------------------------------------------------------------------------
def choose_bid(interval: dict, last: float, rules: dict) -> float:
    """买入挂单价：取低点分布的保守分位（更低=更优价），并受 max_dip_from_last 闸限制。"""
    c = cfg(rules)
    b = c["buy"]
    q = str(b["quantile"])
    target = float(interval["low_px"][q])
    floor = float(last) * (1.0 - float(b["max_dip_from_last"]))
    return r2(max(target, floor))          # 不得低于 现价×(1-max_dip)，防追跌接飞刀


def build_ask_ladder(interval: dict, rules: dict, orig_qty: int,
                     already_sold: int = 0) -> list[dict]:
    """卖出分档挂单：按高点分布 P90/P75/P50 由高到低压价，附累计卖出股数。

    返回 [{rung, quantile, price, target_cum_ratio, sell_qty}]；已卖够的档 sell_qty=0。
    """
    c = cfg(rules)
    s = c["sell"]
    qs = [str(x) for x in s["ladder_quantiles"]]
    cums = [float(x) for x in s["ladder_cum_ratio"]]
    if len(qs) != len(cums):
        raise ValueError("sell.ladder_quantiles 与 ladder_cum_ratio 长度必须一致")
    lot = int(rules["exit"]["sizing"]["lot"])
    high_px = interval["high_px"]
    out: list[dict] = []
    prev_cum = 0.0
    for i, (q, cum) in enumerate(zip(qs, cums)):
        if q not in high_px:
            raise ValueError(f"高点区间缺分位 {q}，无法挂卖出档")
        price = r2(high_px[q])
        target_qty = int(orig_qty * cum // lot) * lot
        sell_qty = max(0, min(orig_qty, target_qty - already_sold))
        if i > 0 and cum <= prev_cum:
            raise ValueError("sell.ladder_cum_ratio 必须严格递增")
        out.append({"rung": i + 1, "quantile": q, "price": price,
                    "target_cum_ratio": cum, "sell_qty": sell_qty})
        prev_cum = cum
    return out


def should_rehang(state: dict, new_price: float, now_dt: datetime,
                   rules: dict) -> tuple[bool, str]:
    """是否撤旧挂新：超时未成交，或新估挂单价相对旧价移动超过阈值。

    state: {placed_at:ISO, price:float, rehangs:int}；new_price 为本轮重估挂单价。
    返回 (是否重挂, 原因)。纯函数（now_dt 注入）。
    """
    c = cfg(rules)
    rh = c["buy"]["rehang"]
    if not rh.get("enabled", True):
        return False, "rehang_disabled"
    # 2027-01-02：次数上限必须先判。旧顺序把这一条写在 timeout / repricing 两个
    # return 之后，等于永远走不到——2026-12-30 000938 实际重挂 23 次（上限 8）。
    if int(state.get("rehangs", 0)) >= int(rh["max_rehangs_per_day"]):
        return False, "max_rehangs_reached"
    try:
        placed = datetime.fromisoformat(state["placed_at"])
    except (KeyError, ValueError, TypeError):
        return True, "no_placed_at"
    minutes = (now_dt - placed).total_seconds() / 60.0
    if minutes >= float(rh["timeout_minutes"]):
        return True, f"timeout_{minutes:.1f}min"
    old = float(state["price"])
    threshold = float(rh["repricing_threshold_pct"])
    if threshold > 0 and old > 0 and abs(new_price - old) / old > threshold:
        return True, f"repriced_{abs(new_price-old)/old*100:.2f}pct"
    return False, "hold"


def fallback_breakeven(cost_basis: float, rules: dict) -> float:
    """止盈兜底的保本价 = cost_basis / (1 - cost.sell_total_pct)。

    与 exit.sizing 的 floor（保本价）同一公式；真源 range_pricing.sell.fallback
    .breakeven_formula。纯函数，不取行情。
    """
    fee = float(rules["cost"]["sell_total_pct"])
    cb = float(cost_basis)
    if not (0.0 <= fee < 1.0) or cb <= 0:
        raise ValueError(f"invalid breakeven inputs: cost_basis={cost_basis} fee={fee}")
    return cb / (1.0 - fee)


def breakeven_gate(price: float, holding: dict, rules: dict) -> tuple[bool, str]:
    """止盈分支保本闸：现价是否在保本价上方（真源 range_pricing.sell.fallback.require_breakeven）。

    2027-01-02 用户确认：14:57 兜底时现价 < 保本价 → 撤单不卖、继续持有（交给 -5% 止损
    与 10 日到期兜底），不再把亏损单记成「止盈」；分档触价与兜底共用这道闸。
    require_breakeven=false 时放行。返回 (可卖, 原因)。
    """
    fb = cfg(rules)["sell"].get("fallback") or {}
    if not fb.get("require_breakeven", False):
        return True, "breakeven_gate_off"
    cb = float(holding.get("cost_basis") or holding.get("entry") or 0)
    if cb <= 0:
        return True, "no_cost_basis"
    floor = fallback_breakeven(cb, rules)
    if float(price) + 1e-9 < floor:
        return False, f"below_breakeven_{floor:.4f}"
    return True, f"at_or_above_breakeven_{floor:.4f}"


def resolve_bid_price(interval: dict, last: float, fixed_limit: float,
                      rules: dict) -> tuple[float, str]:
    """区间估不出/异常时退回固定价；否则给区间保守价。返回 (挂单价, 来源标签)。"""
    c = cfg(rules)
    if not c["buy"].get("enabled", True):
        return r2(fixed_limit), "fallback_disabled"
    try:
        px = choose_bid(interval, last, rules)
        if px <= 0:
            raise ValueError("区间挂单价非正")
        return px, "range_p25"
    except (KeyError, ValueError, TypeError):
        return r2(fixed_limit), "fallback_fixed"


# ---------------------------------------------------------------------------
# 取数（I/O 隔离，非纯函数；watcher 调用，测试可 monkeypatch）
# ---------------------------------------------------------------------------
def fetch_minute_series(code: str, conf: dict, *, timeout: float = 6.0) -> list[dict]:
    """取当日分钟分时序列；失败/无数据返回 []（由调用方走 fallback）。"""
    from stock_selector.quote.tencent import symbol
    prov = conf["data_sources"]["minute"]["provider"]
    sym = symbol(code)
    url = f"{prov}?code={sym}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace")
        payload = json.loads(raw)
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return []
    return parse_minute_series(payload, sym)


def load_hist_bars(code: str, signal_day: str, conf: dict) -> list[dict]:
    """从 Mongo 取 signal_day 之前近 N 日的 5m bars；失败返回 []（走 fallback 分布）。"""
    h = conf["data_sources"]["historical_5m"]
    days = int(h["lookback_days"])
    start = (datetime.strptime(signal_day, "%Y-%m-%d").toordinal() - days)
    start_str = datetime.fromordinal(max(1, start)).strftime("%Y-%m-%d")
    try:
        from pymongo import MongoClient
        client = MongoClient("127.0.0.1", 27017, serverSelectionTimeoutMS=2500)
        col = client["eastmoney_news"]["stock_kline_5m"]
        cur = col.find({"code": code, "date": {"$gte": start_str,
                                                "$lt": signal_day + " 23:59"}},
                       {"date": 1, "high": 1, "low": 1, "close": 1}).sort("date", 1)
        return list(cur)
    except Exception:
        return []


if __name__ == "__main__":
    import json as _json
    rp = active_rules()["range_pricing"]
    series = fetch_minute_series("601126", rp)
    ext = series_extremes(series)
    print("minute bars:", len(series), "extremes:", ext)
    hist = hist_range_quantiles([], rp)
    print("hist fallback:", hist["source"], hist["low_q"])
