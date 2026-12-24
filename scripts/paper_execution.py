"""scripts/paper_execution.py — 影子账号撮合口径纯函数（唯一真源 execution 段）。

只做判定与取价：不碰行情库、不写账本、不推消息。所有时段、开关、取价字段都从
`rules["execution"]` 读，调用方不许另写一份默认值；`at` / `rules` 可注入，便于防漂移测试。

2026-11-12 05:10 用户口径：**9:15 本身就可以挂限价单**；9:25 集合竞价统一撮合产生
开盘价，限价买单价格 >= 开盘价就以**开盘价**成交（拿到更优价），限价低于开盘价则
不成交、委托继续有效。旧的写法把 09:15:13 的瞬时虚拟撮合价 4.15 当成成交价，
那是集合竞价过程中可撤单的中间状态，不是成交价。
"""
from __future__ import annotations

from datetime import datetime, time as dtime

EPS = 0.001          # 价格两位小数 + 浮点误差的容差


def _hhmm(value: str) -> dtime:
    h, m = str(value).split(":")[:2]
    return dtime(int(h), int(m))


def auction_phase(rules: dict, *, at: dtime | None = None) -> str:
    """'auction_pending' = 9:15 挂单阶段（不判成交、不废单）；其余为 'continuous'。

    盘前/盘后由 `paper_watcher.in_session()` 管，这里不重复判断，免得出现第二份时段口径。
    """
    t = at or datetime.now().time()
    cfg = rules["execution"]["auction"]
    start, opened = _hhmm(cfg["place_order_from"]), _hhmm(cfg["no_fill_before"])
    return "auction_pending" if start <= t < opened else "continuous"


def quote_is_tradable(q: dict | None, rules: dict, *, at: dtime | None = None) -> tuple[str, str]:
    """返回 (状态, 原因)。状态三选一：auction_pending / ready / invalid。

    ready 只代表「这张快照可以拿去判成交」，不代表会成交；取价交给 resolve_fill_price()。
    """
    if not q:
        return "invalid", "no_quote"
    if auction_phase(rules, at=at) == "auction_pending":
        return "auction_pending", "9:15 挂单已登记，等 9:25 开盘价"
    vv = rules["execution"]["quote_validity"]
    if vv.get("require_volume_gt_zero") and float(q.get("volume") or 0) <= 0:
        return "invalid", "no_volume"
    price = float(q.get("price") or 0)
    if price <= 0:
        return "invalid", "no_price"
    if vv.get("require_price_in_low_high"):
        low, high = float(q.get("low") or 0), float(q.get("high") or 0)
        if low > 0 and high > 0 and not (low - EPS <= price <= high + EPS):
            return "invalid", "price_out_of_range"
    if vv.get("require_within_limit_range"):
        ld, lu = float(q.get("limit_down") or 0), float(q.get("limit_up") or 0)
        if ld > 0 and lu > 0 and not (ld - EPS <= price <= lu + EPS):
            return "invalid", "price_out_of_limit"
    return "ready", "ok"


def resolve_fill_price(q: dict, order: dict, rules: dict) -> float | None:
    """限价买单这一轮的成交价；None = 不成交（委托继续有效，收盘再撤）。

    优先取 9:25 集合竞价的开盘价 open（execution.auction.matched_price='open'）：
    限价 >= 开盘价 ⇒ 以开盘价成交。开盘价高于限价时委托没成交，之后盘中
    现价 / 卖一回落到限价才成交，取能拿到的更优价。
    """
    limit = float(order["limit_price"])
    auc = rules["execution"]["auction"]
    if auc.get("matched_price") == "open":
        op = float(q.get("open") or 0)
        if op > 0 and op <= limit + EPS:
            return min(op, limit)
    price = float(q.get("price") or 0)
    if price > 0 and price <= limit + EPS:
        return min(price, limit)
    asks = q.get("asks") or []
    ask1 = float(asks[0][0]) if asks and asks[0] and asks[0][0] else 0.0
    if ask1 > 0 and ask1 <= limit + EPS:
        return min(ask1, limit)
    return None


def sell_watch_started(holding: dict, rules: dict, *, day: str | None = None) -> bool:
    """A 股 T+1：买入当日不能卖，次一交易日起才允许盯出场 / 算减仓股数。"""
    cfg = rules["execution"].get("t_plus_1") or {}
    if not cfg.get("enabled") or not cfg.get("no_sell_on_buy_day"):
        return True
    buy_day = str(holding.get("buy_date") or "")
    today = str(day or datetime.now().strftime("%Y-%m-%d"))
    return bool(buy_day) and buy_day < today
