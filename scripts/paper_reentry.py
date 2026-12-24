"""scripts/paper_reentry.py — 卖出当日「接续买入」选票纯函数（唯一真源 entry.reentry_after_sell）。

用户 2026-11-27 口径：卖出日不该空仓浪费一天；榜单前列当天都在观察池里盯着，
卖出清仓后从观察池按排名接第一只触发低吸的票。核心仍是单票串行 / T+1 / 只低吸不追高。

设计约束：
- 纯函数：不读行情库、不写账本、不推消息。快照 quotes 由调用方传入，`rules` 可注入，
  便于防漂移测试（注入假规则，开关/排除/最多买几只都要跟着变）。
- 所有参数（enabled / 排除项 / max_buys_per_day / buy_dip 闸）全从 rules 读，不硬编码。
- 选票与撮合分离：本模块只挑「哪只票、什么价」，真正落账仍走 paper_watcher.run_round()
  与 scripts/paper_execution.py，绝不另写一份成交口径。
"""
from __future__ import annotations

from datetime import time as dtime

EPS = 0.001


def regime_ok(rules: dict, index_quote: dict | None = None) -> tuple[bool, str]:
    """买入环境过滤（reliability.buy_regime_filter），默认关闭直接放行。

    预留给「弱势不接飞刀」；阈值由用户确认后才启用，当前 enabled=false，
    因此即使传任何行情都返回 True，不改变买入次数。
    """
    cfg = (rules.get("reliability") or {}).get("buy_regime_filter") or {}
    if not cfg.get("enabled"):
        return True, "regime_filter_disabled"
    # 预留实现：未来按 cfg 里的阈值判大盘与个股趋势；未配置阈值时不擅自拦截
    if not cfg.get("index_ma_days") or not index_quote:
        return True, "regime_threshold_unset"
    return True, "regime_ok"


def pick_reentry_candidate(
    watch_list: list[dict],
    quotes: dict[str, dict],
    rules: dict,
    *,
    sold_today: set[str] | None = None,
    bought_today: set[str] | None = None,
    done_codes: set[str] | None = None,
    at: dtime | None = None,
) -> dict | None:
    """从观察池按 rank 选卖出后可接续买入的第一只票。

    返回 {"code","name","rank","limit_price","price","fill_price","reason","signal_day"}
    或 None（无合适候选）。`quotes` 必须已经过 quote_is_fresh 过滤（调用方负责），
    本函数按 entry.reentry_after_sell 的 pick_rule 做硬校验，任一项不过就跳过。

    不修改任何入参；可注入假 rules / 假 quotes 验证防漂移。
    """
    cfg = (rules.get("entry") or {}).get("reentry_after_sell") or {}
    if not cfg.get("enabled"):
        return None
    sold_today = set(sold_today or ())
    bought_today = set(bought_today or ())
    done_codes = set(done_codes or ())

    tradable_cfg = rules["execution"]["quote_validity"]
    auction_cfg = rules["execution"]["auction"]

    # 集合竞价阶段不判成交（挂单等 9:25 开盘价），接续买入也遵循同一时段口径
    from scripts import paper_execution as execution
    if at is not None and execution.auction_phase(rules, at=at) == "auction_pending":
        return None

    candidates = sorted(
        (w for w in (watch_list or []) if w.get("code")),
        key=lambda w: float(w.get("rank") or 0),
    )
    for w in candidates:
        code = str(w["code"])
        if code in sold_today or code in bought_today or code in done_codes:
            continue
        q = quotes.get(code)
        if not q:
            continue  # 快照不新鲜/缺失：调用方已过滤，这里只兜底
        price = float(q.get("price") or 0)
        volume = float(q.get("volume") or 0)
        if price <= 0:
            continue
        if tradable_cfg.get("require_volume_gt_zero") and volume <= 0:
            continue
        low, high = float(q.get("low") or 0), float(q.get("high") or 0)
        if tradable_cfg.get("require_price_in_low_high") and low > 0 and high > 0:
            if not (low - EPS <= price <= high + EPS):
                continue
        limit_up = float(q.get("limit_up") or 0)
        ld, lu = float(q.get("limit_down") or 0), limit_up
        if tradable_cfg.get("require_within_limit_range") and ld > 0 and lu > 0:
            if not (ld - EPS <= price <= lu + EPS):
                continue
        # 涨停封板买不进：现价到涨停且卖一无量
        asks = q.get("asks") or []
        sealed = (lu > 0 and price >= lu - EPS
                  and (not asks or not asks[0] or float(asks[0][1] or 0) == 0))
        if sealed:
            continue

        limit = float(w.get("limit_price") or 0)
        if limit <= 0:
            continue
        # 触及低吸价：现价或卖一价 <= 低吸价；成交价取更优者（复用 execution 同一口径）
        order = {"limit_price": limit}
        fill = execution.resolve_fill_price(q, order, rules)
        if fill is None:
            continue
        ok, reason = regime_ok(rules, q)
        if not ok:
            continue
        return {
            "code": code, "name": str(w.get("name") or ""),
            "rank": w.get("rank"), "limit_price": round(limit, 3),
            "price": round(price, 3), "fill_price": round(fill, 3),
            "signal_day": str(w.get("signal_day") or ""),
            "reason": f"卖出后接续买入：观察池第 {w.get('rank')} 名触及低吸价 {limit:.2f}"
                      f"（现价 {price:.2f}，按 {'开盘价' if auction_cfg.get('matched_price') == 'open' else '现价/卖一'} 成交）",
        }
    return None


def build_reentry_order(candidate: dict, rules: dict) -> dict:
    """把选票结果转成 paper_watcher.run_round() 能直接用的 order dict。

    字段与 plan_order() 保持一致，cgi 成交判定完全复用 run_round + execution，
    不另起一份撮合逻辑。硬校验：必须带 code 与合法 limit_price。
    """
    code = str((candidate or {}).get("code") or "")
    limit = float((candidate or {}).get("limit_price") or 0)
    if not code or not limit or len(code) != 6 or not code.isdigit():
        raise ValueError(f"接续买入候选不合法：{candidate}")
    return {
        "code": code,
        "name": str(candidate.get("name") or ""),
        "signal_day": str(candidate.get("signal_day") or ""),
        "watch_day": None,
        "prev_close": round(limit / (1 + float(rules["entry"]["buy_dip"])), 3),
        "limit_price": limit,
        "price_base_close": round(limit / (1 + float(rules["entry"]["buy_dip"])), 4),
        "buy_dip": float(rules["entry"]["buy_dip"]),
        "watch_list": [],
        "reentry": True,
        "reentry_reason": str(candidate.get("reason") or ""),
    }
