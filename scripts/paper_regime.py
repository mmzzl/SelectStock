"""scripts/paper_regime.py — 入场环境过滤（影子模式，只记录不拦截）。

真源：config/paper_book_rules.json 的 reliability.buy_regime_filter。
    用户 2027-01-02 确认：先影子跑 3~4 周，只记录「如果按阈值过滤，会不会拦下这笔」，
    绝不拦截、不减少买入。样本只有 16 笔完整回合（2026-11 ~ 2026-12），阈值是
    数据假设不是结论。

规则（全读真源 thresholds，不在代码里写数）：
    以信号日收盘（= 盯盘日昨收）的日线收盘序列算三项：
      1) 20 日涨幅 < ret20_max_loss   → 深跌不接（默认 -25%）
      2) 收盘相对 MA20 偏离 < dev_ma20_min → 远离均线（默认 -15%）
      3) 5 日涨幅 > ret5_max_gain      → 急涨不追（默认 +25%）
    任一命中 → would_block = True，原因写进影子日志。

纯函数 evaluate_entry_regime(closes, rules) 不取行情；fetch_daily_closes 单独隔离。
本模块不写账本、不碰 state.json / book.jsonl / target.json；影子日志由 watcher 落盘。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import date, timedelta

REPO_NOTE = "参数读 rules['reliability']['buy_regime_filter']；阈值改真源，不在本文件写死。"


def _cfg(rules: dict) -> dict:
    return (rules.get("reliability") or {}).get("buy_regime_filter") or {}


def evaluate_entry_regime(closes: list[float], rules: dict) -> dict:
    """纯函数：输入截止信号日的日线收盘价（旧→新），输出是否会命中过滤。

    返回 {"would_block": bool, "reasons": [...], "metrics": {...},
          "thresholds": {...}, "n_closes": int, "enough_history": bool}
    样本不足 / 数据为空时不拦截（would_block=False），reason 分别为
    insufficient_history / no_data —— 宁可不判，绝不拿缺数据当利空。
    """
    cfg = _cfg(rules)
    th = cfg.get("thresholds") or {}
    ma_days = int(th.get("ma20_days", 20))
    r5n = int(th.get("ret5_lookback", 5))
    r20n = int(th.get("ret20_lookback", 20))
    if ma_days <= 0 or r5n <= 0 or r20n <= 0:
        raise ValueError(f"bad thresholds: {th}")

    vals: list[float] = []
    for x in closes or []:
        try:
            v = float(x)
        except (TypeError, ValueError):
            continue
        if v > 0:
            vals.append(v)

    need = max(ma_days, r20n + 1, r5n + 1)
    base = {"thresholds": th, "n_closes": len(vals)}
    if not vals:
        return {**base, "would_block": False, "reasons": ["no_data"],
                "metrics": {}, "enough_history": False}
    if len(vals) < need:
        return {**base, "would_block": False, "reasons": ["insufficient_history"],
                "metrics": {}, "enough_history": False}

    last = vals[-1]
    ret5 = last / vals[-(r5n + 1)] - 1.0
    ret20 = last / vals[-(r20n + 1)] - 1.0
    ma = sum(vals[-ma_days:]) / ma_days
    dev_ma = last / ma - 1.0

    reasons: list[str] = []
    max_loss = th.get("ret20_max_loss")
    if max_loss is not None and ret20 < float(max_loss):
        reasons.append("ret20_deep_drop")
    min_dev = th.get("dev_ma20_min")
    if min_dev is not None and dev_ma < float(min_dev):
        reasons.append("dev_ma20_low")
    max_gain = th.get("ret5_max_gain")
    if max_gain is not None and ret5 > float(max_gain):
        reasons.append("ret5_surge")

    return {**base, "would_block": bool(reasons), "reasons": reasons,
            "metrics": {"last": round(last, 4), "ret5": round(ret5, 4),
                        "ret20": round(ret20, 4), "ma20": round(ma, 4),
                        "dev_ma20": round(dev_ma, 4)},
            "enough_history": True}


def daily_kline_url(code: str, signal_day: str, count: int = 45) -> tuple[str, str]:
    """拼腾讯日线 URL（截止 signal_day，不取未来数据）。返回 (url, 腾讯符号)。"""
    from stock_selector.quote.tencent import symbol

    sym = symbol(code)
    end = date.fromisoformat(str(signal_day)[:10])
    start = end - timedelta(days=120)
    url = ("https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
           f"?param={sym},day,{start.isoformat()},{end.isoformat()},{int(count)},qfq")
    return url, sym


def parse_daily_closes(payload: dict, sym: str, signal_day: str) -> list[float]:
    """从腾讯 newfqkline 返回体取收盘序列（旧→新，只保留 <= signal_day）。"""
    try:
        node = payload["data"][sym]
        rows = node.get("qfqday") or node.get("day") or []
    except (KeyError, TypeError):
        return []
    out: list[tuple[str, float]] = []
    for row in rows:
        try:
            d, c = str(row[0]), float(row[2])
        except (IndexError, TypeError, ValueError):
            continue
        if c > 0 and d <= str(signal_day)[:10]:
            out.append((d, c))
    out.sort(key=lambda x: x[0])
    return [c for _, c in out]


def fetch_daily_closes(code: str, signal_day: str, rules: dict | None = None,
                       *, timeout: float = 6.0) -> list[float]:
    """取信号日及之前的日线收盘价；任何异常返回 []（影子记录不阻断交易）。"""
    try:
        url, sym = daily_kline_url(code, signal_day)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace")
        return parse_daily_closes(json.loads(raw), sym, signal_day)
    except (urllib.error.URLError, OSError, ValueError, TimeoutError, KeyError):
        return []
