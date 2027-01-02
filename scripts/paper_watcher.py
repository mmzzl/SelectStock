"""scripts/paper_watcher.py — 盘中挂单监控：价格到了就成交，没到就撤，收盘复盘。

用户口径（2026-11-03 20:03 拍板）：
  收盘后出单 → 次日盘中**盯价**，价格到我定的价位就挂单买入；盘中一直没到就一直等，
  收盘撤单。不是「开盘价一把梭」，而是**限价单 + 盘中监控**。

为什么必须这样做（而不是拿开盘价成交）：
  低吸臂的建仓逻辑是「昨天涨停、今天回落时接」。开盘价是当天的第一个价，不代表全天
  有没有回落；直接按开盘价成交等于假设「开盘就能买」，会系统性买在高点。
  真实操作是挂一个低于昨收的限价，盘中回落到了才成交——这正是要纸面验证的东西。

  ⚠️ **2026-11-12 05:10 部分作废（保留原文备查，别据此回改代码）**：
  挂「低于昨收的限价单」这个做法不变，但上面「不是拿开盘价成交」的说法不严谨。
  用户明确「9:15 本身也可以挂单，如果出价比较高，会按开盘价成交」：A 股 9:25
  集合竞价统一撮合，限价买单 >= 开盘价就以**开盘价**成交（拿到更优价）。所以
  成交价该取 9:25 的 open，既不是自己更高的限价，也不是 9:15 过程中的瞬时虚拟价。
  现行口径见 config/paper_book_rules.json 的 execution 段与 scripts/paper_execution.py。

每日时间线（本进程常驻，supervisor 托管；只在交易时段干活，其余时间睡眠）：
  09:15  从 data/paper_book/target.json 取今日委托单（挂单价 = 信号日收盘 ×(1-2%)）
         **挂单登记，但不判成交、不废单**（集合竞价中的价随时可撤，不是成交价）
  09:25  集合竞价统一撮合，快照有成交量且价格有效后：
           - 限价 >= 开盘价 ⇒ 按开盘价成交，记账，落 target.json.done
           - 限价 < 开盘价 ⇒ 不成交，委托继续有效
  09:25 后每 POLL 秒取一次有效快照（成交量>0、现价落在 [low,high] 与涨跌停区间内）：
           - 涨停封板买不进 → 放弃，记错过
           - 盘中现价/卖一回落到挂单价 → 成交，取能拿到的更优价
           - 停牌 / 无成交 / 价格越界 → 不写账本，继续等
  14:57  还没成交 → 撤单，记「未触及」，不追高
  15:05  写当日复盘到 data/paper_book/intraday/{date}.json（挂单价/最低价/最高价/是否成交/
          错失收益），供第二天看「门槛是不是太严」

**卖出监控（2026-11-09 23:15 用户澄清后新增，独立于上面的买入委托）**：
  用户原话「具体卖多少，根据实际盯盘来进行决定」「你要猜当前价格能到多少，
  而不是看到什么价格就卖」——「卖多少」指**股数**，不是成交价。
  持仓期间每轮轮询都做一次计算：先估今日目标价（涨停硬顶 / 近 20 日振幅 − 今日已走振幅 /
  剩余时间 × 强度因子），再看现价在 [保本价, 目标价] 里已兑现多少，按阶梯决定累计应卖比例。
  决策写 data/paper_book/exit_plans/{date}.json（**独立文件**，因为 intraday/{date}.json
  在 14:57 会被买入复盘整体覆盖）。
  ⚠️ **下面这句已作废（2026-11-12 05:45，历史内容保留勿复原）**：「这里只算不记账，
  落账仍由 18:10 paper_book.py --settle 统一负责，避免常驻进程与结算并发写坏账本」。
  用户改为「盘中触价即成交即推」：现在 run_sell_round() 调
  scripts/paper_exit_fill.execute_sell() 立即写 book.jsonl / state.json 并推 exit_filled；
  18:10 --settle 退化为幂等兜底（当天已有该票 sell 流水就跳过，绝不重复卖）。
  口径见 config/paper_book_rules.json 的 execution.intraday_fill。
  ⚠️ **下面这句已作废（2026-12-02 21:11，历史内容保留勿复原）**：「止损触价即按
  实时现价全清」。用户指出 603358 12-02 10:39 现价 18.96 正好是当时日内最低
  （均价 19.38），按现价砸等于卖在恐慌低点。现行：止损先挂『现价×1.005』限价单
  （state.stop_limit_order），现价回到挂单价按更优现价成交，14:57 未成交按现价兜底；
  **分批止盈仍按触发当轮现价成交**，不受挂单段影响。见 execution.intraday_fill.stop_limit。
  同一天只保留累计比例最高的决策，不因价格回落而回退；参数全部来自
  config/paper_book_rules.json 的 exit.sizing。
  ⚠️ **2026-12-16 起「卖出单点触价成交」在分时可用时被分档挂单取代（历史内容保留勿复原）**：
  有浮盈且能取到当日分钟分时，卖出改按高点概率区间 P90/P75/P50 分三档挂限价单
  （触及成交、14:57 兜底，状态 range_sell_state.json）；无分时则回退旧单点触价。
  买入也不再用固定『信号日收盘×(1-2%)』，改按低点概率区间 P25 挂单、15 分钟超时
  或价格移动超阈值撤旧挂新（状态 range_order_state.json）。止损挂单口径不变。
  概率区间口径见 config/paper_book_rules.json 的 range_pricing。
  ⚠️ **2027-01-02 修订（复盘 12 月后用户确认）**：① 买入重挂次数上限真正生效
  （should_rehang 先判 max_rehangs_per_day=8，满 8 次冻结挂单价，不再无限追价；
  旧顺序把次数判断写在 timeout/repricing 之后实际从未生效）；② 止盈分支（分档触价
  与 14:57 兜底共用）加保本闸：现价 < 保本价不卖、继续持有，交给 -5% 止损/10 日到期
  （修 2026-12-25 603882 −1.25% 被记成止盈）；③ 成交后写 regime_shadow.jsonl
  （入场过滤影子模式，只记不拦）。账本与历史流水未动。

**2026-11-10 22:40 起：本进程是唯一盘中盯盘**（主盯盘的 4 个常驻进程已停用）。
按用户两次补充把「盯盘范围」扩开，但**下单范围没变**：
  - 观察池 = 榜单前 `watch_scope.observe_top_n` 只（17:50 由 nextday_order.py 写进
    target.json 的 watch_list，低吸价走 paper_order_pricing.observe_limit_price()）
    + 当日委托单 + 当前持仓，去重后最多 12 只，腾讯快照一次批量请求；
  - 只有榜单第 1 名的委托单会成交记账（account.max_positions=1 不变），观察票
    只推策略绝不写账本；**持仓票自 2026-11-12 05:45 起触价即落账**（旧句
    「持仓票绝不写账本」已作废，见 execution.intraday_fill）；
  - 推送出口统一是 `scripts/paper_notify.py`（钉钉 ding_ops、按天幂等、失败不阻断）。
    全部渠道/事件/降噪/自检阈值来自 `config/paper_book_rules.json` 的 notification 段。
  - 停掉 link_watchdog 后，连续取价失败由本进程自检推 watcher_unhealthy 兜底，
    进程崩溃仍由 supervisor autorestart 拉起。

**2026-11-11 07:35 新增快照日期闸（旧写法已作废，别复原）**：
  腾讯 qt.gtimg.cn 在开盘前/集合竞价会回吐**上一交易日收盘**快照。2026-11-11 07:30
  盘前实测 601188 `quote_time=20261110161448, price=4.61=涨停, asks=[]`；11-10 是
  普涨、观察池多只票涨停封板。若 09:15 第一轮直接拿它判定：run_round() 会把委托单
  误判「涨停封板买不进」→ mark_done() 废掉当日委托单，run_watch_round() 会推 7 条
  昨天的假信号且按天幂等当天锁死。现在一律先过 `quote_is_fresh()`：只有
  `watch_scope.quote_freshness.field`（quote_time）的日期 == 盯盘日才参与任何判定；
  整批都不新鲜就**整轮跳过**（不推、不写、不算取价失败），等快照翻日再恢复。
  口径只在 config/paper_book_rules.json 写一份，代码不硬编码字段或开关。

**2026-11-12 05:10 新增撮合闸 + T+1（旧 run_round 已作废，别复原）**：
  旧实现 09:15 第一轮就拿 q['price'] 判成交（fill_px = min(现价, 挂单价)），把
  601188 在 09:15:13 的瞬时虚拟撮合价 4.15（当日跌停价、可撤单试单）写成 entry，
  而当日真实开盘 4.31、最低 4.20、跌停 4.15，4.15 从未成交。现在 run_round() 先过
  `paper_execution.quote_is_tradable()`（9:15-9:25 只挂单 / 成交量 / 价格区间 / 涨跌停），
  成交价走 `resolve_fill_price()` 优先取 open。另：A 股 T+1，买入当日不可卖出，
  `run_sell_round()` 用 `sell_watch_started()` 直接跳过买入日；买入当日仍推
  holding_status 状态，但不产生 exit_plan。18:10 结算的 plan_exit() 用
  sub.iloc[1:] 跳过买入日，已天然符合，不要在结算层再写第二份口径。

**2026-11-25 新增单票串行硬闸（旧写法已作废，别复原）**：
  watcher 原来无条件用新委托覆盖 `state.holding`：11-19 买入 001389 300 股后，
  11-20 09:25 买入 601133 时把 001389 从持仓字段顶掉，001389 的止损从此没人盯，
  买入款 ¥24,645.32 也没有对应卖出回款，现金假性只剩 ¥8,039.54。现在 `run_round()`
  与常驻主循环都先过 `buy_blocked_by_holding()`：只要 `holding` 里是另一只票，
  就跳过买入，等卖完再考虑这张委托；符合真源 `account.max_positions=1 /
  buy_only_when_flat=true`，不是新增口径。

只写 data/paper_book/ 下的文件，不动任何线上选股与诊断逻辑。

用法：
    python3 scripts/paper_watcher.py --once        # 冒烟：跑一轮就退出
    python3 scripts/paper_watcher.py               # 常驻（supervisor 用这个）
    python3 scripts/paper_watcher.py --status      # 看今天的状态
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from scripts import paper_execution as execution            # noqa: E402  撮合口径纯函数
from scripts import paper_exit_fill as exit_fill            # noqa: E402  共享落账纯函数
from scripts import paper_exit_planner as planner          # noqa: E402
from scripts import paper_range_pricing as range_pricing    # noqa: E402  概率区间动态挂单纯函数
from scripts import paper_regime as regime                   # noqa: E402  入场环境过滤（影子模式，只记不拦）
from scripts import paper_notify                           # noqa: E402  交易策略推送
from scripts.paper_book import active_rules                # noqa: E402  唯一真源

PAPER_DIR = REPO / "data" / "paper_book"
TARGET = PAPER_DIR / "target.json"          # 今日目标（nextday_order.py 写）
STATE = PAPER_DIR / "state.json"            # 与 paper_book.py 共用一本账
BOOK = PAPER_DIR / "book.jsonl"
INTRADAY = PAPER_DIR / "intraday"           # 每日盘中复盘
EXIT_PLAN_DIR = PAPER_DIR / "exit_plans"     # 盘中减仓决策（与买入复盘分开）
RANGE_ORDER_STATE = PAPER_DIR / "range_order_state.json"   # 概率区间买入挂单状态（独立于账本）
RANGE_SELL_STATE = PAPER_DIR / "range_sell_state.json"     # 概率区间卖出分档状态（独立于账本）
REGIME_SHADOW = PAPER_DIR / "regime_shadow.jsonl"          # 2027-01-02 入场过滤影子日志（只记不拦）

CAPITAL = 25_000.0
SIDE_COST = 0.0005
SELL_FEE = 0.001       # 卖出佣金 + 印花税，与 paper_book.SELL_FEE 一致
POLL = 5               # 秒
LIMIT_UP_RATIO = 1.098
# buy_dip 不再硬编码（2026-11-10）：target.json 里带的值由 nextday_order.py 从
# config/paper_book_rules.json 的 entry.buy_dip 读出；缺字段时才回查真源。


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def read_json(p: Path) -> dict:
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_json(p: Path, d: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def append_book(rows: list[dict]) -> None:
    if not rows:
        return
    PAPER_DIR.mkdir(parents=True, exist_ok=True)
    with BOOK.open("a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def load_state() -> dict:
    st = read_json(STATE)
    if not st:
        return {"cash": CAPITAL, "start_equity": CAPITAL, "started": now(), "holding": None}
    return st


def save_state(st: dict) -> None:
    write_json(STATE, st)


def in_session(t: dtime) -> bool:
    return dtime(9, 15) <= t <= dtime(15, 5)


# 观察池一轮的行情状态：三态而不是 bool，才能把「快照还没翻到今天」和「接口挂了」分开
QUOTE_READY = "ready"
QUOTE_STALE = "stale"
QUOTE_FAILED = "failed"


def quote_is_fresh(q: dict | None, *, day: str | None = None,
                   rules: dict | None = None) -> bool:
    """腾讯快照是否属于盯盘当日。纯函数：不碰行情库，day / rules 均可注入。

    `watch_scope.quote_freshness` 是唯一真源；字段与开关都不在代码里另写一份。
    只有 enabled=false（排障用）才放行全部快照，正常交易必须 true。
    """
    cfg = (rules or active_rules())["watch_scope"]["quote_freshness"]
    if not cfg.get("enabled"):
        return True
    field = cfg["field"]
    stamp = str((q or {}).get(field) or "").strip()
    return stamp[:8] == str(day or today()).replace("-", "")[:8]


def fetch_quote(code: str) -> dict | None:
    """取单票快照；上一交易日的回吐快照一律当「没取到」，绝不能拿去做成交判定。"""
    from stock_selector.quote import tencent
    try:
        q = tencent.fetch([code]).get(code)
    except Exception:
        return None
    return q if quote_is_fresh(q) else None


def buy(st: dict, code: str, name: str, signal_day: str, price: float,
        note: str) -> dict | None:
    """按 2.5 万买满整手（限价单成交价 = 挂单价，实际可能更优，这里取挂单价保守）。"""
    qty = int(st["cash"] // (price * 100)) * 100
    if qty <= 0:
        return None
    amt = qty * price
    fee = amt * SIDE_COST
    st["cash"] -= amt + fee
    st["holding"] = {"code": code, "name": name, "qty": qty, "orig_qty": qty,
                     "sold_qty": 0, "entry": price,
                     "cost_basis": round((amt + fee) / qty, 4), "buy_date": today(),
                     "signal_day": signal_day}
    return {"kind": "buy", "ts": now(), "signal_day": signal_day, "date": today(),
            "code": code, "name": name, "qty": qty, "price": round(price, 3),
            "fee": round(fee, 2), "cost_basis": st["holding"]["cost_basis"],
            "note": note}


def plan_order() -> dict | None:
    """读 target.json，算出今天的挂单价；返回待监控订单或 None。

    **只盯 signal_day 之后的下一个交易日**：target.json 是收盘后（17:50）生成的，
    当天晚上就已经存在了，如果不管日期就拿实时价判断，会把「今天已涨停」误判成
    「明天买不进」。所以用 signal_day 与今天比对：今天必须严格晚于信号日才开盯。
    """
    tgt = read_json(TARGET)
    if not tgt or not tgt.get("code"):
        return None
    if tgt.get("done") or tgt.get("skipped"):
        return None
    signal_day = str(tgt.get("signal_day") or "")
    if not signal_day:
        return None
    d = today()
    if d <= signal_day:
        return None       # 还是信号日本身（收盘后刚出单）→ 明天再盯
    if tgt.get("watch_day") and tgt["watch_day"] != d:
        return None       # 这张单已经属于别的日子了
    # prev_close 的语义（2026-11-10 修正）：**盯盘日的昨收 = 信号日收盘价**。
    # 旧版 nextday_order.py 写的是「信号日前收」，整体错位一个交易日：601188 在
    # 11-10 涨停收 4.61，却用 11-09 的 4.19 挂 4.11（低于次日跌停价，永远不成交），
    # 而且 4.19×1.098=4.60 会把次日正常价位误判成涨停封板。
    # 现在 target.json 带 price_base_close，三处必须自洽，否则宁可不出单也不按错价买。
    base = tgt.get("price_base_close")
    if base is None:
        print("[watcher] target.json 缺 price_base_close（旧口径单），拒绝出单；"
              "请重新运行 scripts/nextday_order.py 生成委托单")
        return None
    prev_close = float(base)
    if prev_close <= 0:
        return None
    if abs(prev_close - float(tgt.get("prev_close") or 0)) > 0.011:
        print(f"[watcher] target.json 基准不一致：price_base_close={base} "
              f"prev_close={tgt.get('prev_close')}，拒绝出单（请重新生成委托单）")
        return None
    dip = float(tgt.get("buy_dip") if tgt.get("buy_dip") is not None
                else active_rules()["entry"]["buy_dip"])
    price = round(prev_close * (1 + dip), 2)
    if (tgt.get("limit_price") is not None
            and abs(float(tgt["limit_price"]) - price) > 0.011):
        print(f"[watcher] target.json 挂单价与基准不符：limit_price="
              f"{tgt.get('limit_price')} 应为 {price:.2f}，拒绝出单")
        return None
    return {"code": str(tgt["code"]), "name": tgt.get("name", ""),
            "signal_day": signal_day, "watch_day": d,
            "prev_close": round(prev_close, 3), "limit_price": price,
            "price_base_close": round(prev_close, 4), "buy_dip": dip,
            "watch_list": tgt.get("watch_list") or []}   # 17:50 出单时写好的观察池，只观察不买


def buy_blocked_by_holding(st: dict, code: str) -> str | None:
    """返回阻塞买入的持仓代码；空仓或就是同一只票时返回 None。

    2026-11-19/20 事故：持仓 001389 被 601133 的新买单直接覆盖，买入款扣了却
    再无卖出回款。真源 `account.max_positions=1 / buy_only_when_flat=true` 要求
    卖出后才能买新的；这个闸只执行既有规则，不另写一份口径。
    """
    h = st.get("holding") or {}
    held = str(h.get("code") or "")
    return held if held and held != str(code) else None


def _range_cfg(rules: dict) -> dict | None:
    """取 range_pricing 配置；关闭或缺段返回 None（退回固定价挂单）。"""
    c = rules.get("range_pricing")
    return c if c and c.get("enabled") else None


def reset_range_states() -> None:
    """换日重置独立挂单状态文件（绝不碰账本 state.json/book.jsonl）。"""
    for p in (RANGE_ORDER_STATE, RANGE_SELL_STATE):
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


def refresh_buy_limit(order: dict, rules: dict, *, at: datetime | None = None) -> dict:
    """每轮重估今日低点概率区间 → 动态更新委托单挂单价；撤旧挂新状态写独立文件。

    纯估计与选价走 paper_range_pricing（可注入）；本函数只负责取分时/历史数据、
    读写 range_order_state.json。撮合判定不在这里——run_round 仍用 order['limit_price']。
    返回诊断字典（挂单价已写回 order['limit_price']）。
    """
    c = _range_cfg(rules)
    if not c or not c.get("buy", {}).get("enabled", True):
        return {"source": "disabled"}
    at = at or datetime.now()
    day = today()
    code = str(order["code"])

    state = read_json(RANGE_ORDER_STATE) if RANGE_ORDER_STATE.exists() else {}
    if state.get("day") != day or state.get("code") != code:
        state = {}                       # 换日/换票重置

    # 取当日分时（失败走 fallback：保持当前挂单价不动，不改撮合）
    series = range_pricing.fetch_minute_series(code, c)
    if not series:
        return {"source": "no_minute_data", "limit_price": order["limit_price"]}

    # 历史分位：signal_day 之前的 5m 分布（到不了就走 fallback 对称分布）
    bars = range_pricing.load_hist_bars(code, str(order["signal_day"]), c)
    hist = range_pricing.hist_range_quantiles(bars, c)

    # 实时快照构造 quote（用上一轮已取价 cache 不可用，这里单独取一次；失败不动挂单）
    q = fetch_quote(code)
    if not q:
        return {"source": "no_quote", "limit_price": order["limit_price"]}
    quote = {k: q.get(k) for k in ("price", "prev_close", "high", "low",
                                   "limit_up", "limit_down", "vol_ratio",
                                   "outer_volume", "inner_volume", "avg_price")}
    quote["prev_close"] = order["prev_close"]   # 盯盘日昨收 = 信号日收盘（唯一基准）
    interval = range_pricing.estimate_range(quote, series, hist, rules)
    last = float(q.get("price") or quote["prev_close"])
    new_price, source = range_pricing.resolve_bid_price(
        interval, last, float(order["limit_price"]), rules)

    # 首挂：登记状态并写回挂单价
    if not state:
        state = {"day": day, "code": code, "price": new_price,
                 "placed_at": at.isoformat(timespec="seconds"), "rehangs": 0,
                 "source": source, "interval": interval["low_px"],
                 "why": interval["why"]}
        order["limit_price"] = new_price
        write_json(RANGE_ORDER_STATE, state)
        return {"source": "first_placed", "limit_price": new_price, "why": source}

    # 已挂单：判断是否撤旧挂新
    do_rehang, reason = range_pricing.should_rehang(state, new_price, at, rules)
    write_json(RANGE_ORDER_STATE, {**state,
                                   "last_check": at.isoformat(timespec="seconds"),
                                   "last_est_price": new_price, "last_reason": reason})
    if do_rehang:
        state.update({"price": new_price, "placed_at": at.isoformat(timespec="seconds"),
                      "rehangs": int(state.get("rehangs", 0)) + 1,
                      "source": source, "interval": interval["low_px"],
                      "why": interval["why"], "last_reason": reason})
        write_json(RANGE_ORDER_STATE, state)
        order["limit_price"] = new_price
        return {"source": "rehang", "limit_price": new_price, "reason": reason}
    # 维持原挂单价（区间已算但不改价）
    order["limit_price"] = float(state["price"])
    return {"source": "hold", "limit_price": float(state["price"]), "reason": reason}


def clear_buy_range_state() -> None:
    """买入成交/放弃后清掉买入挂单状态（卖出状态由卖出逻辑自行维护）。"""
    if RANGE_ORDER_STATE.exists():
        try:
            RANGE_ORDER_STATE.unlink()
        except OSError:
            pass


def mark_done(peak: dict) -> None:
    tgt = read_json(TARGET)
    if not tgt:
        return
    if peak.get("filled"):
        tgt["done"] = True
    else:
        tgt["skipped"] = True
        tgt["skip_reason"] = peak.get("note", "")
    write_json(TARGET, tgt)


def _log_regime_shadow(order: dict, rules: dict) -> dict | None:
    """2027-01-02：入场过滤影子记录（reliability.buy_regime_filter，只记不拦）。

    成交时评估一次「按真源阈值会不会拦下这笔」，追加写 regime_shadow.jsonl；
    不改订单、不改账本、不阻断交易，任何异常只打印不抛。样本攒够再决定是否启用。
    """
    try:
        cfg = (rules.get("reliability") or {}).get("buy_regime_filter") or {}
        if not (cfg.get("shadow") or cfg.get("mode") == "shadow"):
            return None
        code = str(order.get("code") or "")
        sig = str(order.get("signal_day") or "")
        ev = regime.evaluate_entry_regime(regime.fetch_daily_closes(code, sig, rules), rules)
        rec = {"date": today(), "code": code, "signal_day": sig,
               "would_block": ev["would_block"], "reasons": ev["reasons"],
               "metrics": ev["metrics"], "n_closes": ev["n_closes"],
               "enough_history": ev["enough_history"], "thresholds": ev["thresholds"],
               "rule_version": rules.get("revision") or rules.get("version"), "ts": now()}
        REGIME_SHADOW.parent.mkdir(parents=True, exist_ok=True)
        with REGIME_SHADOW.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec
    except Exception as e:                         # 影子记录失败绝不影响成交/账本
        print(f"[watcher] {now()} regime shadow 记录失败（忽略）：{e}")
        return None


def run_round(order: dict, st: dict, peak: dict, *, rules: dict | None = None,
              at: dtime | None = None) -> str:
    """跑一轮：返回 'filled' / 'wait' / 'give_up' / 'notradable'。

    撮合判定全部走 scripts/paper_execution.py（参数读 rules["execution"]）：
    9:15-9:25 只挂单不判成交；9:25 后要求有成交量、价格在 [low,high] 与涨跌停区间内，
    成交价优先取 9:25 开盘价 open（限价 >= 开盘价时拿更优价）。
    """
    r = rules or active_rules()
    blocked = buy_blocked_by_holding(st, order["code"])
    if blocked:
        peak["note"] = (f"持仓 {blocked} 未卖出，按单票串行规则暂不买入 {order['code']}")
        return "holding_blocked"
    q = fetch_quote(order["code"])
    if not q:
        return "notradable"           # 停牌 / 昨收快照（quote_is_fresh 已挡）
    state, why = execution.quote_is_tradable(q, r, at=at)
    if state == "auction_pending":
        peak["note"] = r["execution"]["no_fill_actions"]["auction_pending"]
        return "wait"                 # 挂单已登记，等 9:25 开盘价；绝不拿瞬时虚拟价记账
    if state == "invalid":
        return "notradable"           # 无成交量 / 价格越界 / 缺价，不写账本也不废单

    price = float(q.get("price") or 0)
    peak["high"] = max(peak.get("high") or 0, float(q.get("high") or price))
    peak["low"] = min(peak.get("low") or 9e9, float(q.get("low") or price))
    peak["last"] = price

    lu = float(q.get("limit_up") or order["prev_close"] * LIMIT_UP_RATIO)
    # 涨停封板：现价到涨停且卖一无量（买不到）
    asks = q.get("asks") or []
    sealed = price >= lu - 0.001 and (not asks or (asks[0][1] if asks else 0) == 0)
    if sealed:
        peak["note"] = f"涨停封板 {price:.2f}"
        return "give_up"

    fill_px = execution.resolve_fill_price(q, order, r)
    if fill_px is None:
        return "wait"                 # 开盘价/现价都没到限价，委托继续有效
    op = float(q.get("open") or 0)
    if r["execution"]["auction"]["matched_price"] == "open" and abs(op - fill_px) < 0.001:
        note = (f"9:25 集合竞价按开盘价 {fill_px:.2f} 成交"
                f"（挂 {order['limit_price']:.2f}，限价高于开盘价拿更优价）")
    else:
        note = f"盘中限价成交（挂 {order['limit_price']:.2f}，现价 {price:.2f}）"
    rec = buy(st, order["code"], order["name"], order["signal_day"], fill_px, note)
    if rec is None:
        peak["note"] = "现金不足一手"
        return "give_up"
    append_book([rec])
    save_state(st)
    _log_regime_shadow(order, r)
    peak["filled"] = True
    peak["fill_price"] = fill_px
    peak["fill_fee"] = rec["fee"]
    peak["fill_qty"] = rec["qty"]
    peak["note"] = rec["note"]
    return "filled"


def _codes_traded_today(day: str | None = None) -> tuple[set[str], set[str]]:
    """返回 (当日卖出票集合, 当日买入票集合)，只看未 voided 的有效流水。

    接续买入用它排除「刚卖出的票」（避免卖完当天买回自己）与「当日已买过的票」
    （保证同一自然日最多买 1 只）。口径来自 entry.reentry_after_sell.exclude。
    """
    day = day or today()
    sold: set[str] = set()
    bought: set[str] = set()
    path = PAPER_DIR / "book.jsonl"
    if not path.exists():
        return sold, bought
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("voided") or r.get("date") != day:
            continue
        code = str(r.get("code") or "")
        if not code:
            continue
        if r.get("kind") == "sell":
            sold.add(code)
        elif r.get("kind") == "buy":
            bought.add(code)
    return sold, bought


def run_reentry_round(st: dict, rules: dict) -> str:
    """卖出清仓后当日接续买入：从观察池按排名选第一只触及低吸的票，复用 run_round 落账。

    返回 'reentry_filled' / 'no_candidate' / 'skip'。以下任一即 skip：
    - entry.reentry_after_sell.enabled=false；
    - 仍有持仓（非空仓）；
    - 当日无卖出成交（不是接续场景）；
    - 当日已买过票（含原委托成交，保证每天最多买 1 只）。

    不另写撮合逻辑：选票走 paper_reentry 纯函数，落账走 run_round + execution，
    与当日委托单完全同一套成交口径。
    """
    cfg = (rules.get("entry") or {}).get("reentry_after_sell") or {}
    if not cfg.get("enabled"):
        return "skip"
    if st.get("holding"):
        return "skip"
    day = today()
    sold, bought = _codes_traded_today(day)
    if not sold or bought:
        return "skip"

    tgt = read_json(TARGET)
    watch_list = list(tgt.get("watch_list") or [])
    if not watch_list:
        return "skip"                      # 旧口径单或没有观察池，无票可接
    codes = [str(w.get("code") or "") for w in watch_list if w.get("code")]
    from stock_selector.quote import tencent
    try:
        quotes = tencent.fetch(codes)
    except Exception as e:
        print(f"[watcher] 接续买入取价异常（不影响其它判定）：{e}")
        return "no_candidate"
    fresh = {c: q for c, q in quotes.items() if quote_is_fresh(q, day=day, rules=rules)}

    from scripts import paper_reentry as reentry
    done_codes = {str(tgt.get("code"))} if tgt.get("done") else set()
    cand = reentry.pick_reentry_candidate(
        watch_list, fresh, rules,
        sold_today=sold, bought_today=bought, done_codes=done_codes,
    )
    if not cand:
        return "no_candidate"

    order = reentry.build_reentry_order(cand, rules)
    peak: dict = {}
    res = run_round(order, st, peak, rules=rules)
    if res != "filled":
        return "no_candidate"
    INTRADAY.mkdir(parents=True, exist_ok=True)
    write_json(INTRADAY / f"{day}.json",
               {"date": day, "order": order, "reentry": True, **peak})
    h = st.get("holding") or {}
    paper_notify.emit("buy_filled", {
        "code": order["code"], "name": order.get("name", ""),
        "price": peak.get("fill_price"), "qty": peak.get("fill_qty") or h.get("qty"),
        "fee": peak.get("fill_fee"), "cost_basis": h.get("cost_basis"),
        "cash": st.get("cash"), "note": cand["reason"],
    }, rules=rules, dedupe_key=f"{day}:{order['code']}")
    print(f"[watcher] {now()} 接续买入 {order['code']} @ {peak.get('fill_price')}（卖出日不空仓）")
    return "reentry_filled"


def _workdays_since(day_str: str, ref: str) -> int:
    """工作日近似计数（不剔节假日）。只用于推送文案，绝不参与任何交易判定。"""
    try:
        cur = datetime.strptime(str(day_str)[:10], "%Y-%m-%d").date()
        end = datetime.strptime(str(ref)[:10], "%Y-%m-%d").date()
    except Exception:
        return 0
    n = 0
    while cur < end:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            n += 1
    return n


def run_watch_round(order: dict | None, st: dict, rules: dict) -> str:
    """观察池一轮：榜单前 N 只 + 持仓票 + 委托单一起盯，只推策略、绝不写账本。

    2026-11-10 22:45 / 23:01 用户两次补充：「可以多盯几个」「持仓也一起盯」。
    **下单范围不变**：成交判定仍只走 `run_round()` 里那一张委托单，观察票与持仓
    状态只发钉钉，不产生任何 buy/sell 记录。腾讯快照一批可取 60 只，这里最多 12 只，
    一次请求即可。

    返回三态而不是 bool（2026-11-11）：
      QUOTE_READY  有当日快照，本轮判定已做；
      QUOTE_STALE  接口通但整批还是昨收快照 → 主循环整轮跳过，不推不写不算失败；
      QUOTE_FAILED 接口异常 / 一张都没取到 → 计入连续取价失败自检。
    """
    watch_list = list((order or {}).get("watch_list") or [])
    if not watch_list:
        # 委托单成交/放弃后 plan_order() 返回 None，观察池仍要整天可盯，直接回读 target
        watch_list = list(read_json(TARGET).get("watch_list") or [])
    holding = st.get("holding") or {}
    hcode = str(holding.get("code") or "")
    ocode = str((order or {}).get("code") or "")
    codes: list[str] = []
    for c in [str(w.get("code") or "") for w in watch_list] + [hcode, ocode]:
        if c and c not in codes:
            codes.append(c)
    if not codes:
        return QUOTE_READY                # 今天没票可盯，不算取价失败

    from stock_selector.quote import tencent
    try:
        quotes = tencent.fetch(codes)
    except Exception as e:
        print(f"[watcher] 观察池取价异常：{e}")
        return QUOTE_FAILED
    if not quotes:
        return QUOTE_FAILED

    day = today()
    # 快照日期闸：腾讯盘前/集合竞价会回吐上一交易日收盘价，拿它判涨停会废掉当日委托单、
    # 推一堆昨天的假信号。只要整批都不新鲜就整轮跳过；部分新鲜则只对新鲜票做判定
    # （停牌票的旧快照也在这一步被滤掉）。口径来自 watch_scope.quote_freshness。
    fresh = {c: q for c, q in quotes.items() if quote_is_fresh(q, day=day, rules=rules)}
    if not fresh:
        return QUOTE_STALE
    quotes = fresh
    ex = rules["exit"]

    # 1) 持仓票每日策略状态：即使未达保本价、没有减仓决策也要推一条
    qh = quotes.get(hcode) if hcode else None
    if qh and float(qh.get("price") or 0) > 0:
        px = float(qh["price"])
        cb = float(holding.get("cost_basis") or holding.get("entry") or 0)
        entry = float(holding.get("entry") or 0)
        floor = cb / (1 - SELL_FEE) if cb else 0.0
        cap = int(ex.get("max_hold_trading_days", 10))
        paper_notify.emit("holding_status", {
            "code": hcode, "name": holding.get("name", ""), "qty": holding.get("qty"),
            "price": px, "entry": entry, "breakeven": round(floor, 4),
            "pnl_pct": (px / cb - 1) * 100 if cb else 0.0,
            "stop_price": round(entry * (1 + float(ex.get("stop_pct", -0.05))), 2),
            "held_days": _workdays_since(str(holding.get("buy_date") or day), day),
            "max_hold_days": cap, "buy_date": holding.get("buy_date"),
            "sellable": execution.sell_watch_started(holding, rules, day=day),
        }, rules=rules, dedupe_key=f"{day}:{hcode}")

    # 2) 观察票：按同一套低吸 / 涨停否决逻辑算「若按这套策略今天会怎样」
    for w in watch_list:
        c = str(w.get("code") or "")
        if not c or c == ocode or c == hcode:
            continue                      # 委托单与持仓各有自己的事件，别重复推
        q = quotes.get(c)
        if not q:
            continue
        px = float(q.get("price") or 0)
        if px <= 0:
            continue
        lp = float(w.get("limit_price") or 0)
        lu = float(q.get("limit_up") or 0)
        asks = q.get("asks") or []
        ask1 = asks[0][0] if asks and asks[0] else None
        sealed = (lu > 0 and px >= lu - 0.001
                  and (not asks or (asks[0][1] if asks else 0) == 0))
        if sealed:
            signal = "涨停封板买不进"
            note = "开盘即封板，按 entry.limit_up_veto 记错过，不追高"
        elif lp > 0 and (px <= lp or (ask1 is not None and ask1 <= lp)):
            signal = "回落到低吸价"
            note = (f"现价 {px:.2f} 已到低吸价 {lp:.2f}，"
                    "按 -2% 低吸口径本可挂单成交")
        else:
            continue
        paper_notify.emit("watch_signal", {
            "code": c, "name": w.get("name", ""), "rank": w.get("rank"),
            "signal": signal, "limit_price": lp, "price": px,
            "buy_dip": w.get("buy_dip"), "note": note,
        }, rules=rules, dedupe_key=f"{day}:{c}:{signal}")
    return QUOTE_READY


def _sell_ladder_interval(code: str, q: dict, rules: dict, amp_cache: dict,
                          day: str) -> dict | None:
    """为卖出分档构造高点概率区间；分时/历史取不到则退回 None（走单点触价）。"""
    c = _range_cfg(rules)
    if not c or not c.get("sell", {}).get("enabled", True):
        return None
    series = range_pricing.fetch_minute_series(code, c)
    if not series:
        return None
    signal_day = str(q.get("signal_day") or "")
    if not signal_day:
        st = load_state()
        signal_day = str((st.get("holding") or {}).get("signal_day") or day)
    bars = range_pricing.load_hist_bars(code, signal_day, c)
    hist = range_pricing.hist_range_quantiles(bars, c)
    return range_pricing.estimate_range(q, series, hist, rules)


def run_range_sell_ladder(h: dict, q: dict, quote: dict, price: float,
                          rules: dict, amp_cache: dict, day: str,
                          at: dtime) -> dict | None:
    """卖出分档挂单状态机（仅止盈分支；止损由 run_sell_round 先行处理）。

    按高点概率区间 P90/P75/P50 由高到低挂限价卖单：现价触及某档即按更优现价
    成交该档股数；14:57 未触及的剩余持仓按现价兜底全清。状态写独立
    range_sell_state.json，不碰账本；落账走 exit_fill.execute_sell（与旧口径同一份）。
    返回 None 表示本轮无可-action（继续等），否则返回成交/挂单诊断。
    """
    c = _range_cfg(rules)
    code = str(h["code"])
    state = read_json(RANGE_SELL_STATE) if RANGE_SELL_STATE.exists() else {}
    if state.get("day") != day or state.get("code") != code:
        state = {}

    st = load_state()
    h = st.get("holding")
    if not h or str(h["code"]) != code:
        return None
    orig_qty = int(h.get("orig_qty") or h["qty"])
    sold_qty = int(h.get("sold_qty") or (orig_qty - int(h["qty"])))

    interval = _sell_ladder_interval(code, q, rules, amp_cache, day)
    if interval is None and not state:
        return None                       # 拿不到分时区间且无既有挂单 → 交回单点触价

    if not state:
        if interval is None:
            return None
        ladder = range_pricing.build_ask_ladder(interval, rules, orig_qty, sold_qty)
        state = {"day": day, "code": code, "orig_qty": orig_qty,
                 "ladder": ladder, "placed_at": now(), "range_source": True}
        write_json(RANGE_SELL_STATE, state)
        return {"sell_ladder_placed": True, "ladder": ladder, "price": price}

    ladder = state.get("ladder") or []
    fallback = False
    try:
        fallback = at >= _hhmm(c["sell"]["fallback"]["after"])
    except Exception:
        fallback = at >= dtime(14, 57)

    # 2027-01-02：止盈分支加保本闸（真源 range_pricing.sell.fallback.require_breakeven）。
    # 现价 < 保本价 → 分档触价与 14:57 兜底都不卖、继续持有（交给 -5% 止损 / 10 日
    # 到期兜底），不再把亏损单记成「止盈」（2026-12-25 603882 @27.70 -1.25% 的教训）。
    gate_ok, gate_why = range_pricing.breakeven_gate(price, h, rules)

    cfg_fill = rules["execution"]["intraday_fill"]
    if not cfg_fill.get("enabled", True):
        return {"decision_only": True, "ladder": ladder}

    fills: list[dict] = []
    for rung in ladder:
        if rung.get("done"):
            continue
        target_px = float(rung["price"])
        # 触及：现价 >= 挂单价（限价卖单可成交），或尾盘兜底；两者都要过保本闸
        hit = price >= target_px - execution.EPS
        if not (hit or fallback) or not gate_ok:
            continue
        # 本次应卖 = 累计目标 - 已卖，按整手
        cum_target = int(orig_qty * float(rung["target_cum_ratio"]))
        lot = int(rules["exit"]["sizing"]["lot"])
        want = max(0, (cum_target // lot) * lot - sold_qty)
        want = min(want, int(h["qty"]))
        if want <= 0:
            rung["done"] = True
            continue
        px = price   # 触及按现价（更优），14:57 兜底也按现价；价差由挂单价与现价决定
        rec = exit_fill.execute_sell(st, h, qty=want, price=px, reason="止盈",
                                     day=day, rules=rules,
                                     plan={"ceiling": float(rung["price"]),
                                           "target_cum_ratio": rung["target_cum_ratio"],
                                           "progress": 1.0,
                                           "sell_qty": want},
                                     note=(f"分档挂单第{rung['rung']}档 {rung['quantile']}分位 "
                                           f"挂 {target_px:.2f}，"
                                           + ("触及现价成交" if hit else "14:57 兜底")))
        append_book([rec])
        save_state(st)
        h = st["holding"] if st.get("holding") else h
        sold_qty = int((st.get("holding") or {}).get("sold_qty") or sold_qty + want)
        rung["done"] = True
        fills.append({"ts": rec["ts"], "price": rec["price"], "qty": rec["qty"],
                      "rung": rung["rung"], "reason": rec.get("reason")})
        paper_notify.emit("exit_filled", {
            "code": code, "name": h.get("name", ""), "day": day,
            "price": rec["price"], "qty": rec["qty"], "reason": "止盈",
            "realized": rec["realized"],
            "remaining_qty": rec["remaining_qty"], "cash": st["cash"],
            "note": rec.get("note"),
        }, rules=rules, dedupe_key=f"{day}:{code}:ladder:{rung['rung']}")
        if not st.get("holding") or int(h.get("qty") or 0) <= 0:
            break

    if not gate_ok and not fills:
        state["ladder"] = ladder
        state["updated_at"] = now()
        state["breakeven_blocked"] = {"at": now(), "price": price, "why": gate_why,
                                      "fallback": fallback}
        if not state.get("breakeven_blocked_notified"):
            print(f"[watcher] {now()} {code} 止盈分支被保本闸拦下："
                  f"现价 {price:.2f}（{gate_why}），不卖、继续持有")
            state["breakeven_blocked_notified"] = True
        write_json(RANGE_SELL_STATE, state)
        return {"sell_ladder": True, "fills": [], "fallback": fallback,
                "blocked_below_breakeven": True, "why": gate_why,
                "price": price,
                "remaining": int((st.get("holding") or {}).get("qty") or 0)}

    state["ladder"] = ladder
    state["updated_at"] = now()
    if fills or fallback:
        p = EXIT_PLAN_DIR / f"{day}.json"
        EXIT_PLAN_DIR.mkdir(parents=True, exist_ok=True)
        cur = read_json(p) if p.exists() else {}
        cur_fills = list(cur.get("fills") or []) + fills
        cur.update({"date": day, "code": code, "fills": cur_fills,
                    "range_sell_ladder": ladder, "last_quote": quote,
                    "updated_at": now()})
        write_json(p, cur)
    all_done = all(r.get("done") for r in ladder)
    if all_done or not st.get("holding"):
        if RANGE_SELL_STATE.exists():
            try:
                RANGE_SELL_STATE.unlink()
            except OSError:
                pass
    else:
        write_json(RANGE_SELL_STATE, state)
    return {"sell_ladder": True, "fills": fills, "fallback": fallback,
            "price": price, "remaining": int((st.get("holding") or {}).get("qty") or 0)}


def _hhmm(value: str) -> dtime:
    h, m = str(value).split(":")[:2]
    return dtime(int(h), int(m))


def run_sell_round(h: dict, rules: dict, amp_cache: dict,
                   at: dtime | None = None) -> dict | None:
    """持仓票盘中一轮：止损优先（挂单等反弹 / 14:57 兜底）→ 止盈触价落账 → 推 exit_filled。

    2026-11-12 05:45 起不再「只算不记账」；2026-12-02 21:11 起止损不再按现价砸，
    改为挂高价限价单 + 尾盘兜底，口径见 execution.intraday_fill.stop_limit。
    每轮重新 load_state，落账后 save_state；下一轮读到新的 sold_qty，
    build_exit_plan 的 sell_qty 自然归零，同一累计比例不会重复卖。
    18:10 --settle 靠 book.jsonl 的当日流水幂等跳过，绝不二次卖出。

    `at` 只为测试注入时刻；常驻进程不传，走 execution.auction_phase() 的实时时钟。
    返回带 "gate" 的字典表示「这一轮被闸拦下、没写账本」，调用方可据此只推状态。
    """
    code = str(h["code"])
    day = today()
    if not execution.sell_watch_started(h, rules, day=day):
        return None                     # A 股 T+1：买入当日不可卖，只推状态不算减仓
    cfg = rules["execution"]["intraday_fill"]
    q = fetch_quote(code)
    if not q or not q.get("price"):
        return None
    if not quote_is_fresh(q, day=day, rules=rules):
        return None                     # 昨收快照整轮跳过，不拿旧价成交
    # 2026-11-12 23:05 修：卖出也必须过 execution.quote_validity 那道闸。
    # 11-12 09:15:20 那笔 601188「止损 3.86」就是这么造出来的假成交：3.86 是
    # 4.29×(1-10%) 的跌停价，也是 9:15 集合竞价里的瞬时虚拟撮合价，全天最低 4.14
    # 从未成交过。真源 execution.quote_validity 早就写明「已过 9:25 + 有成交量 +
    # 现价落在 [low,high]/[跌停,涨停] 内才算成交」，是 run_sell_round 没调用。
    at = at or datetime.now().time()            # 挂单兜底与行情闸共用同一时刻
    status, why = execution.quote_is_tradable(q, rules, at=at)
    if status != "ready":
        return {"gate": status, "why": why}     # auction_pending / invalid 都不落账
    price = float(q["price"])
    # 跌停封板卖不出（execution.no_fill_actions.limit_down_sealed_sell）：
    # 价格贴在跌停上说明买盘被打光，这笔「成交」在实盘里不可能发生。
    ld = float(q.get("limit_down") or 0)
    if ld > 0 and price <= ld + execution.EPS:
        return {"gate": "limit_down_sealed", "why": f"跌停 {ld:.2f} 封死卖不出"}

    st = load_state()
    h = st.get("holding")
    if not h or str(h["code"]) != code:
        return None
    quote = {k: q.get(k) for k in ("price", "high", "low", "prev_close", "limit_up",
                                   "limit_down", "vol_ratio", "outer_volume",
                                   "inner_volume", "avg_price")}

    # 1) 止损优先级最高。2026-12-02 起：触价不按现价砸，改为挂高价限价单 + 尾盘兜底。
    #    挂单状态写在 state.stop_limit_order，跨轮次保持；分批止盈分支不受影响。
    cfg_sl = rules["execution"]["intraday_fill"].get("stop_limit") or {}
    sl_enabled = bool(cfg_sl.get("enabled", True))
    plan = None
    stop_order = st.get("stop_limit_order") or {}
    active_stop = (sl_enabled and stop_order.get("code") == code
                   and str(stop_order.get("day")) == day)

    if active_stop:
        order_px = float(stop_order["order_price"])
        line = exit_fill.stop_line(h, rules)
        hit = exit_fill.stop_limit_reached(price, order_px)
        fallback = exit_fill.stop_limit_fallback(at, rules)
        if not hit and not fallback:
            # 挂单继续有效，本轮不写账本；留一条可追踪的状态
            st["stop_limit_order"] = {**stop_order, "last_check": now(), "last_price": price}
            save_state(st)
            p = EXIT_PLAN_DIR / f"{day}.json"
            EXIT_PLAN_DIR.mkdir(parents=True, exist_ok=True)
            cur = read_json(p) if p.exists() else {}
            cur.update({"date": day, "code": code, "stop_limit_order": st["stop_limit_order"],
                        "last_quote": quote, "updated_at": now()})
            write_json(p, cur)
            return {"pending_stop_limit": True, "order_price": order_px,
                    "price": price, "fallback_in": not fallback}
        # 成交：现价 >= 挂单价取更优现价；兜底按现价
        qty, reason = int(h["qty"]), "止损"
        how = "回到挂单价" if hit else "14:57 尾盘兜底"
        note = (f"止损挂单 {order_px:.2f}，{how} @ {price:.2f}；"
                f"触发时现价 {stop_order.get('trigger_price')} / 止损线 {line:.4f}")
        st.pop("stop_limit_order", None)
    elif price <= exit_fill.stop_line(h, rules):
        line = exit_fill.stop_line(h, rules)
        qty, reason = int(h["qty"]), "止损"
        if sl_enabled:
            order_px = exit_fill.stop_limit_price(price, rules, q)
            st["stop_limit_order"] = {
                "code": code, "day": day, "order_price": order_px,
                "trigger_price": price, "stop_line": line, "qty": qty,
                "placed_at": now(), "reason": "止损挂单等反弹 / 14:57 兜底",
            }
            save_state(st)
            p = EXIT_PLAN_DIR / f"{day}.json"
            EXIT_PLAN_DIR.mkdir(parents=True, exist_ok=True)
            cur = read_json(p) if p.exists() else {}
            cur.update({"date": day, "code": code, "stop_limit_order": st["stop_limit_order"],
                        "last_quote": quote, "updated_at": now()})
            write_json(p, cur)
            return {"stop_limit_placed": True, "order_price": order_px,
                    "price": price, "stop_line": line}
        note = f"盘中现价 {price:.2f} <= 止损线 {line:.4f}，剩余持仓一次全清"
    else:
        # 2026-12-16：卖出分档挂单为主。有分时区间时按高点概率区间
        # P90/P75/P50 挂限价卖单，触及成交、14:57 兜底；状态写独立文件。
        # 止损分支与 execution.intraday_fill.enabled 排障开关均不受影响。
        c = _range_cfg(rules)
        if c and c.get("sell", {}).get("enabled", True):
            lr = run_range_sell_ladder(h, q, quote, price, rules, amp_cache, day, at)
            if lr is not None:
                return lr                       # 分档已接管（挂单中或成交）

        # 回退：无分时区间 / 分档关闭 → 原单点目标价触价成交口径
        key = (day, code)
        if key not in amp_cache:                # qlib 初始化较重，一天只算一次
            amp_cache[key] = planner.recent_amplitude(code, day, rules)
        plan = planner.build_exit_plan(
            q, h, rules, amp_pct=amp_cache[key],
            sell_fee=float(rules["cost"]["sell_total_pct"]), day=day)
        if plan is None:
            return None
        p = EXIT_PLAN_DIR / f"{day}.json"
        cur = read_json(p) if p.exists() else {}
        old = cur.get("exit_plan") or {}
        if old and float(old.get("target_cum_ratio") or 0) >= plan["target_cum_ratio"]:
            return old                          # 同一档已落账，价格回落不回退
        qty, reason = int(plan["sell_qty"]), "止盈"
        note = (f"盘中触价：累计应卖 {plan['target_cum_ratio']:.0%} → 本次 {qty} 股")

    if not cfg.get("enabled", True):
        # 排障 / 防漂移：关掉开关就退回「只算不记账」，绝不写账本
        if st.pop("stop_limit_order", None) is not None:
            save_state(st)                  # 清掉挂单，避免排障期间状态残留
        if plan is not None:
            EXIT_PLAN_DIR.mkdir(parents=True, exist_ok=True)
            write_json(EXIT_PLAN_DIR / f"{day}.json",
                       {"date": day, "code": code, "exit_plan": plan,
                        "last_quote": quote, "updated_at": now(),
                        "decision_only": True})
        return {"decision_only": True, "qty": qty, "reason": reason, "plan": plan}

    px = exit_fill.clamp_fill_price(price, q)
    rec = exit_fill.execute_sell(st, h, qty=qty, price=px, reason=reason,
                                 day=day, rules=rules, plan=plan, note=note)
    append_book([rec])
    save_state(st)

    EXIT_PLAN_DIR.mkdir(parents=True, exist_ok=True)
    p = EXIT_PLAN_DIR / f"{day}.json"
    cur = read_json(p) if p.exists() else {}
    fills = list(cur.get("fills") or [])
    fills.append({"ts": rec["ts"], "reason": reason, "price": rec["price"],
                  "qty": rec["qty"], "remaining_qty": rec["remaining_qty"],
                  "source": rec.get("source")})
    cur.update({"date": day, "code": code, "fills": fills,
                "last_quote": quote, "updated_at": now()})
    if plan is not None:
        cur["exit_plan"] = plan          # read-modify-write，保留盘前 preview
    write_json(p, cur)

    why = None
    if plan is not None:
        why = (f"目标价 {plan.get('ceiling'):.2f}，已兑现 {plan.get('progress'):.0%}，"
               f"累计应卖 {plan.get('target_cum_ratio'):.0%}")
    paper_notify.emit("exit_filled", {
        "code": code, "name": h.get("name", ""), "day": day,
        "price": rec["price"], "qty": rec["qty"], "reason": reason,
        "realized": rec["realized"], "remaining_qty": rec["remaining_qty"],
        "cash": st["cash"], "why": why, "note": rec.get("note"),
    }, rules=rules, dedupe_key=f"{day}:{code}:{reason}:{rec['sold_qty']}")
    print(f"[watcher] {now()} 盘中成交 {code} {reason} @ {rec['price']:.2f} "
          f"卖 {rec['qty']} 股，剩 {rec['remaining_qty']} 股，现金 {st['cash']:.2f}")
    return rec


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="只跑一轮（冒烟）")
    ap.add_argument("--status", action="store_true", help="看今天状态")
    ap.add_argument("--poll", type=int, default=POLL)
    args = ap.parse_args()
    rules = active_rules()          # 规则真源；缺失/非 ACTIVE 直接抛错，不静默用旧口径

    if args.status:
        tgt = read_json(TARGET)
        p = INTRADAY / f"{today()}.json"
        ep = EXIT_PLAN_DIR / f"{today()}.json"
        print(json.dumps({"target": tgt, "today": read_json(p),
                          "exit_plan": read_json(ep)}, ensure_ascii=False, indent=1))
        return 0

    amp_cache: dict = {}
    order = plan_order()
    if args.once:
        st0 = load_state()
        run_watch_round(order, st0, rules)     # 冒烟也验观察池（幂等，不会刷屏）
        if st0.get("holding"):
            run_sell_round(st0["holding"], rules, amp_cache)
        if order is None:
            tgt = read_json(TARGET)
            print(f"[watcher] 今天没有待监控的委托（target: {tgt.get('code')} "
                  f"signal_day={tgt.get('signal_day')} done={tgt.get('done')} "
                  f"skipped={tgt.get('skipped')}）；信号日当天不出手，等下一个交易日")
            return 0
        st = load_state()
        peak: dict = {}
        refresh_buy_limit(order, rules)     # 2026-12-16：冒烟也走概率区间挂单
        res = run_round(order, st, peak, rules=rules)
        print(f"[watcher] {order['code']} 挂 {order['limit_price']:.2f} → {res} {peak}")
        if res in ("filled", "give_up"):
            INTRADAY.mkdir(parents=True, exist_ok=True)
            write_json(INTRADAY / f"{today()}.json", {"date": today(), "order": order, **peak})
            mark_done(peak)
        return 0

    if order is None:
        print(f"[watcher] {now()} 无委托，常驻等下一个交易日")

    # 常驻：每个交易日 09:15 起盯，14:57 收工写复盘
    filled = False
    peak: dict = {}
    fail_streak = 0
    fail_limit = int(rules["notification"]["health"]["max_consecutive_quote_failures"])
    while True:
        t = datetime.now().time()
        if not in_session(t):
            if order and t > dtime(14, 57) and not filled and not peak.get("closed"):
                peak["closed"] = True
                peak["note"] = peak.get("note") or "收盘未触及，撤单"
                INTRADAY.mkdir(parents=True, exist_ok=True)
                write_json(INTRADAY / f"{today()}.json",
                           {"date": today(), "order": order, **peak})
                paper_notify.emit("order_cancelled", {
                    "code": order["code"], "name": order.get("name", ""),
                    "limit_price": order["limit_price"], "high": peak.get("high"),
                    "low": peak.get("low"), "last": peak.get("last"),
                    "note": peak.get("note"),
                }, rules=rules, dedupe_key=f"{today()}:{order['code']}")
            time.sleep(30)
            # 新的一天重新取单，并清掉昨天的振幅缓存与概率区间挂单状态
            order, peak, filled = plan_order(), {}, False
            amp_cache.clear()
            reset_range_states()
            fail_streak = 0
            continue

        # 观察池（榜单前 N + 持仓 + 委托单）：只推策略，不下单、不写账本
        st_sell = load_state()
        try:
            qstate = run_watch_round(order, st_sell, rules)
        except Exception as e:
            qstate = QUOTE_FAILED
            print(f"[watcher] 观察池异常（不影响买入监控）：{e}")
        if qstate == QUOTE_STALE:
            # 腾讯还没把快照翻到今天：观察 / 减仓 / 买入整轮都不做。
            # 这不是故障 —— 不推假信号、不废单、也不计入连续取价失败。
            time.sleep(args.poll)
            continue
        ok_q = (qstate == QUOTE_READY)

        # 卖出监控独立于买入委托：有持仓就算一轮「还能到多少 / 该卖多少股」
        try:
            if st_sell.get("holding"):
                run_sell_round(st_sell["holding"], rules, amp_cache)
        except Exception as e:
            print(f"[watcher] 卖出计算异常（不影响买入监控）：{e}")

        res = None
        sold_today, bought_today = _codes_traded_today()
        if order is None or filled:
            # 原委托已完成/放弃 → 2026-11-28 接续：卖出清仓当日从观察池再接一只，
            # 避免卖出日空仓浪费一天（entry.reentry_after_sell；内部保证当日只买1只）
            if not filled:
                st = load_state()
                reentry_res = run_reentry_round(st, rules)
                if reentry_res == "reentry_filled":
                    filled = True
            time.sleep(30)
        else:
            st = load_state()
            # 2026-11-28：原委托票若就是当日刚卖出的票，禁止卖完当天买回自己，
            # 交给接续逻辑按排名选别的观察票（entry.reentry_after_sell.exclude）
            if order["code"] in sold_today:
                # 委托票当日已卖出：这张委托使命结束，直接作废 order（不再判成交、
                # 也不推撤单），交给接续逻辑按观察池排名另选一只。
                print(f"[watcher] {now()} 委托票 {order['code']} 当日已卖出，"
                      f"不买回自己，转观察池接续")
                # 标记 target skipped，防止循环末尾 plan_order() 又读回这张已作废单
                tgt = read_json(TARGET)
                if tgt.get("code") == order["code"]:
                    tgt["skipped"] = True
                    tgt["skip_reason"] = "委托票当日已卖出，不买回自己（entry.reentry_after_sell）"
                    write_json(TARGET, tgt)
                order = None
                st2 = load_state()
                if run_reentry_round(st2, rules) == "reentry_filled":
                    filled = True
            else:
                blocked = buy_blocked_by_holding(st, order["code"])
                if blocked:
                    if not peak.get("holding_blocked"):
                        peak["holding_blocked"] = True
                        peak["note"] = (f"持仓 {blocked} 未卖出，"
                                        f"按单票串行规则暂不买入 {order['code']}")
                        print(f"[watcher] {now()} {peak['note']}")
                    res = "holding_blocked"
                else:
                    # 2026-12-16：概率区间动态挂单——每轮重估今日低点分位，
                    # 15 分钟超时/价格明显移动则撤旧挂新；撮合判定仍走 run_round。
                    try:
                        binfo = refresh_buy_limit(order, rules)
                        if binfo.get("source") in ("first_placed", "rehang"):
                            peak["range_buy"] = binfo
                            print(f"[watcher] {now()} 概率区间挂单 {binfo['source']} "
                                  f"{order['code']} → {binfo['limit_price']:.2f} "
                                  f"({binfo.get('reason') or binfo.get('why')})")
                    except Exception as e:
                        print(f"[watcher] 区间挂单重估异常（保持原挂单价）：{e}")
                    res = run_round(order, st, peak, rules=rules)
            if res == "filled":
                filled = True
                clear_buy_range_state()     # 2026-12-16：买入成交，清掉动态挂单状态
                # 2026-11-11 修：成交后必须把 target.json 标 done，与 give_up 分支一致。
                # 否则非交易时段每 30 秒 plan_order() 又读到这张未完成的单，会把已成交
                # 的委托单当成「收盘未触及」推一条假的 order_cancelled（且失败重试会刷屏）。
                mark_done(peak)
                INTRADAY.mkdir(parents=True, exist_ok=True)
                write_json(INTRADAY / f"{today()}.json", {"date": today(), "order": order, **peak})
                print(f"[watcher] {now()} 成交 {order['code']} @ {peak.get('fill_price')}")
                h = st.get("holding") or {}
                paper_notify.emit("buy_filled", {
                    "code": order["code"], "name": order.get("name", ""),
                    "price": peak.get("fill_price"), "qty": peak.get("fill_qty") or h.get("qty"),
                    "fee": peak.get("fill_fee"), "cost_basis": h.get("cost_basis"),
                    "cash": st.get("cash"), "note": peak.get("note"),
                }, rules=rules, dedupe_key=f"{today()}:{order['code']}")
            elif res == "give_up":
                clear_buy_range_state()     # 2026-12-16：放弃买入，清掉动态挂单状态
                INTRADAY.mkdir(parents=True, exist_ok=True)
                write_json(INTRADAY / f"{today()}.json", {"date": today(), "order": order, **peak})
                mark_done(peak)
                print(f"[watcher] {now()} 放弃 {order['code']}：{peak.get('note')}")
                paper_notify.emit("buy_give_up", {
                    "code": order["code"], "name": order.get("name", ""),
                    "note": peak.get("note"), "limit_price": order["limit_price"],
                    "price": peak.get("last"),
                }, rules=rules, dedupe_key=f"{today()}:{order['code']}")
                order = None

        # 连续取价失败自检：link_watchdog 已停用，由本链路兜底（每天最多一条）
        if ok_q and res != "notradable":
            fail_streak = 0
        else:
            fail_streak += 1
            if fail_streak >= fail_limit:
                paper_notify.emit("watcher_unhealthy", {
                    "consecutive_failures": fail_streak,
                    "code": (order or {}).get("code", ""),
                    "name": (order or {}).get("name", ""),
                    "last_error": "腾讯快照无返回 / DNS 解析失败",
                }, rules=rules, dedupe_key=today())

        if order is None or filled:
            order = plan_order() if not filled else order
        else:
            time.sleep(args.poll)
        # 换日：把昨天的 pending 复位
        if order and order.get("watch_day") and order["watch_day"] != today():
            order, peak, filled = plan_order(), {}, False
            reset_range_states()
            fail_streak = 0


if __name__ == "__main__":
    raise SystemExit(main())
