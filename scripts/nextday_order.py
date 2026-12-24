"""scripts/nextday_order.py — 明日委托单：把下午的选股榜变成一张能照着下单的单子。

为什么单独一张：`day_ranking` 只给「哪只票、排第几、多少分」，不含价格（它的 docstring
明说不含价格）。真下单还缺三件事——挂什么价、买多少股、含费用后要花多少钱。
这三件事钉在这里算，别在 App 或账本里各算一份。

⚠️ 下面这段 11-03 12:07 的「无条件买入 / 挂前收×1.095」口径**已作废**，
现行是「盘中限价低吸 -2%」。只留作历史说明，禁止据此改代码：
    ~~本金 2.5 万；无条件买入；挂单 = 前收 × 1.095；股数按今收估算~~

**现行买入口径（唯一真源 config/paper_book_rules.json 的 entry 段）**：
- 本金 2.5 万；每天最多买 1 只（榜单第一名）；卖出后才能买新的。
- 委托单是给**信号日的下一个交易日**用的，那一天的昨收 = **信号日收盘价**。
  `limit_price = round(signal_day_close × (1 + buy_dip), 2)`，buy_dip 默认 −2%。
- 2026-11-10 修正：以前错把「信号日的前一交易日收盘」当昨收，整体错位一天。
  601188 在 11-10 涨停收 4.61，旧算法用 11-09 的 4.19 挂 4.11（比次日跌停价 4.15
  还低，永远成交不了）；正确是 4.52。605577 也因这个 bug 在 11-05 错过 15.00 的低点。
- 定价逻辑在 `scripts/paper_order_pricing.py`（纯函数，参数全读规则真源，含基准错位硬校验）。
- ⚠️ 2026-12-16 起：此处算出的 `limit_price`（−2%）只是**初始种子价 / 分时不可用时的回退价**。
  盘中有当日分钟分时后，paper_watcher.py 按 range_pricing 段用概率区间（低点 P25）动态
  重估挂单价、15 分钟超时撤旧挂新。委托单仍须以信号日收盘为基准（本脚本校验不变），
  但盯盘日实际挂单价由 watcher 在区间内决定，可能高于或低于这个种子价。见 range_pricing。

委托单字段：
    code/name      买入标的
    price_base_close / watch_prev_close   定价基准 = 信号日收盘 = 盯盘日昨收
    prev_close     信号日前一交易日收盘（只用于算当日涨幅，不参与定价）
    limit_price    挂单价（= price_base_close × (1 + buy_dip)）
    est_price      信号日收盘价，仅作比较
    qty            股数（整手 100 的倍数，按挂单价估算，含费用不超现金）
    amount/fee_est/cash_needed/cash_left   金额与费用
    no_fill_if     什么情况不成交（没回落到挂单价 / 涨停封板）
    reason         为什么选它（名次 + 分数 + 当日涨幅）

**观察池（2026-11-10 22:45 / 23:01 用户补充）**：出单时还把榜单前
`watch_scope.observe_top_n` 只写进 `target.json` 的 `watch_list`，每只的低吸价走
`paper_order_pricing.observe_limit_price()`（与委托单共用 buy_dip、基准错位闸、跌停闸，
不另写一份 ×0.98），供唯一盘中盯盘 `paper_watcher.py` 多盯几只并推 `watch_signal`；
持仓票也已纳入观察池，每天推一条 `holding_status`。
**下单范围不变**：只有榜单第 1 名的委托单会成交记账，观察票与持仓状态绝不写账本。
出单后由 `scripts/paper_notify.py` 推 `order_created` 到钉钉 `ding_ops`（按天幂等）。

用法：
    python3 scripts/nextday_order.py                    # 出明日委托单（榜单第一名）
    python3 scripts/nextday_order.py --rank 2           # 指定买第几名
    python3 scripts/nextday_order.py --json out.json    # 同时落一份机器可读的
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

CAPITAL = 25_000.0
# 费用、buy_dip、定价基准全部来自 config/paper_book_rules.json
# （2026-11-10 起不再在这里硬编码 SIDE_COST / TRANSFER_FEE / PAPER_BUY_DIP，
#   避免又出现第三份口径；改动一律走 scripts/paper_order_pricing.py）


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rank", type=int, default=1, help="买榜单第几名（默认 1）")
    ap.add_argument("--cash", type=float, default=None,
                    help="可用现金（默认按账本 state.json；没有就 25000）")
    ap.add_argument("--json", default=None, help="另存一份 JSON")
    args = ap.parse_args()

    # 与 8003 线上服务用同一套模型/票池（batchH_r1 + universe + 低吸闸门），
    # 否则会静默回退到 data/qlib/model 的老臂，打出另一个榜（2026-11-03 教训）
    from stock_selector_qlib import online_env
    online_env.apply()
    from stock_selector_qlib import serving
    rows = serving.day_ranking()
    if not rows:
        print("榜单为空，今日无委托")
        return 1
    if args.rank > len(rows):
        print(f"榜单只有 {len(rows)} 只，取不到第 {args.rank} 名")
        return 1
    pick = rows[args.rank - 1]

    # 可用现金：优先账本状态
    cash = args.cash
    if cash is None:
        st = REPO / "data" / "paper_book" / "state.json"
        if st.exists():
            cash = float(json.loads(st.read_text(encoding="utf-8")).get("cash") or CAPITAL)
        else:
            cash = CAPITAL

    # 取榜单日收盘价（股数估算参考价）+ 前一交易日收盘价（算挂单价上限）
    serving.init_qlib()
    from qlib.data import D
    sym = pick["qlib_symbol"]
    df = D.features([sym], ["$close", "$high", "$low"],
                    start_time=pick["date"], end_time=pick["date"])
    if df is None or df.empty:
        print(f"{pick['code']} 在 {pick['date']} 没有行情，无法定价")
        return 1
    if df["$close"].isna().all():
        print(f"{pick['code']} 在 {pick['date']} 的收盘价是 NaN（面板还没落到这天）")
        return 1
    close = float(df["$close"].iloc[0])

    # 前收：**按交易日历定位到 signal_day 的前一个交易日再取那一格**，不是取窗口里的倒数第二根。
    # 2026-11-05 踩过的坑：11-04 晚上生成单子时面板日历还停在 11-03（当天面板增量跑了
    # --scope pool 而不是 universe），窗口 end_time=11-04 拿回来的最后一根是 11-03，
    # `.iloc[-2]` 于是落到 11-02 的 13.00 —— 但 605577 在 11-04 收 15.73，
    # 挂单 14.30×0.98=14.01 永远接不到，而 11-05 最低 15.00 本可成交（正确价 15.73×0.98=15.42）。
    # 这种错位不报错、不告警，只把挂单价算低一档，是「影子账号一直不成交」最隐蔽的一种成因。
    # 改成按日历显式定位 + 缺格直接失败，宁可不出单也不出错价。
    # ⚠️ 但 2026-11-10 发现：这次只修了「取哪一格」，没修「该用哪一天的收盘」——
    #    上面注释自己写的「正确价 15.73×0.98=15.42」用的正是信号日收盘 15.73，
    #    而代码却仍在用前一交易日的 14.30 定价。基准日错位整整一个交易日，
    #    现已改由 paper_order_pricing.compute_pricing(close, prev_close, cash) 统一定价，
    #    这里取到的 prev_close 只保留给 chg_pct / 审计使用。
    cal = [str(x)[:10] for x in D.calendar(end_time=pick["date"])]
    if pick["date"] not in cal:
        print(f"面板日历里没有 {pick['date']}（日历末尾 {cal[-1]}），今天不出单")
        return 1
    idx = cal.index(pick["date"])
    if idx == 0:
        print(f"{pick['code']} 在 {pick['date']} 之前没有交易日，无法算前收")
        return 1
    prev_day = cal[idx - 1]
    ph = D.features([sym], ["$close"], start_time=prev_day, end_time=prev_day)
    if ph is None or ph.empty or ph["$close"].isna().all():
        print(f"{pick['code']} 前收（{prev_day}）是空的，面板这只票落后了，今天不出单")
        return 1
    prev_close = float(ph["$close"].iloc[0])
    if prev_day != cal[idx - 1] or prev_day == pick["date"]:
        print(f"前收日期定位异常：signal_day={pick['date']} prev_day={prev_day}")
        return 1
    print(f"  前收取自 {prev_day}（signal_day={pick['date']} 的前一交易日；"
          f"只用于算涨幅，**不参与定价**）")
    # ---------------------------------------------------------------- 定价
    # 2026-11-10 修正：基准是「信号日收盘 close」= 盯盘日昨收，不是 prev_close。
    # 以前用 prev_close 会整体错位一个交易日：601188 在 11-10 涨停收 4.61，
    # 旧算法用 11-09 的 4.19 挂 4.11，比次日跌停价 4.15 还低，永远接不到。
    # 全部参数（buy_dip / 费用 / 基准定义）从规则真源读，并有基准错位硬校验。
    from scripts import paper_order_pricing as pricing
    rules = pricing.active_rules()
    try:
        p = pricing.compute_pricing(close, prev_close, cash, rules)
    except ValueError as e:
        print(f"定价失败，今天不委托（避免出错价）：{e}")
        return 1
    buy_dip = p["buy_dip"]
    order = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "signal_day": pick["date"],
        "buy_day": "下一交易日",
        "code": pick["code"],
        "name": "",
        "rank": pick["rank"],
        "score": round(float(pick["score"]), 4),
        "chg_pct": round(float(pick.get("chg") or 0) * 100, 2),
        **p,
        "no_fill_if": ["盘中一直没回落到挂单价（收盘撤单，不追高）",
                       "涨停封板买不进"],
        "reason": (f"榜单第 {pick['rank']} 名（分数 {pick['score']:.3f}），"
                   f"当日涨幅 {float(pick.get('chg') or 0) * 100:+.2f}%"),
    }

    # ------------------------------------------------- 观察池（多盯几个，只观察不买）
    # 用户 2026-11-10 22:45「盯盘的时候，应该可以多盯几个吧，本来每天选出的股票都没有几只」。
    # 榜单是 300 只池打分、腾讯快照一批可取 60 只，多盯几乎零成本。低吸价走
    # observe_limit_price() —— 与委托单共用 buy_dip 和两道基准硬闸，不另写一份 ×0.98。
    # **下单范围不变**：只有榜单第 1 名的委托单会成交记账，观察票绝不写账本。
    n = int(rules["watch_scope"]["observe_top_n"])
    signal_day = str(pick["date"])
    watch_list: list[dict] = []
    try:
        picks = rows[:n]
        syms = [str(r["qlib_symbol"]) for r in picks if r.get("qlib_symbol")]
        closes: dict[str, float] = {}
        if syms:
            df_w = D.features(syms, ["$close"], start_time=signal_day, end_time=signal_day)
            if df_w is not None and not df_w.empty:
                for inst, sub in df_w.groupby(level=0):
                    v = sub["$close"].dropna()
                    if len(v):
                        closes[str(inst)] = float(v.iloc[-1])
        for i, row in enumerate(picks, 1):
            c = closes.get(str(row.get("qlib_symbol")))
            if not c or c <= 0:
                continue
            try:
                obs = pricing.observe_limit_price(c, rules)
            except ValueError as e:
                print(f"  观察票 {row.get('code')} 定价跳过：{e}")
                continue
            watch_list.append({
                "code": str(row.get("code")), "name": str(row.get("name") or ""),
                "rank": i, "score": round(float(row.get("score") or 0), 4),
                "signal_close": obs["signal_close"], "limit_price": obs["limit_price"],
                "buy_dip": obs["buy_dip"], "price_base": obs["price_base"],
                "is_order": i == int(pick["rank"]),
            })
    except Exception as e:
        # 观察池取不到不影响委托单：宁可少盯几只，也不能让 17:50 出单失败
        print(f"  观察池构建失败（不影响委托单）：{e}")
    order["watch_list_size"] = len(watch_list)

    print(f"\n=== 明日委托单（{order['signal_day']} 收盘后生成）===\n")
    print(f"  买入      {order['code']}　（榜单第 {order['rank']} 名）")
    print(f"  挂单价    {order['limit_price']:.2f}　（= 信号日收盘 {close:.2f} × "
          f"(1{buy_dip:+.1%})，回落 {abs(buy_dip):.0%} 才接）")
    print(f"  参考价    {order['est_price']:.2f}　（= 信号日收盘 = 盯盘日昨收，定价基准）")
    print(f"  涨幅依据  {prev_close:.2f}　（信号日前收，只用于算涨幅，不参与定价）")
    print(f"  跌停参考  {order['limit_down_ref']:.2f}　（挂单价必须高于它才可能成交）")
    print(f"  数量      {order['qty']} 股（{order['qty'] // 100} 手）")
    print(f"  预估金额  {order['amount']:,.2f}（按挂单价成交的上限）")
    print(f"  预估费用  {order['fee_est']:,.2f}（佣金+过户费，卖出另收印花税）")
    print(f"  需要现金  {order['cash_needed']:,.2f}　可用 {order['cash_available']:,.2f}　"
          f"剩余 {order['cash_left']:,.2f}")
    print(f"\n  成交方式：盘中**盯价挂单**——现价 ≤ 挂单价即成交；没到就等，收盘撤单不追高。")
    print(f"  不成交条件：")
    for cond in order["no_fill_if"]:
        print(f"    · {cond}")
    print(f"\n  选它的理由：{order['reason']}")

    if args.json:
        Path(args.json).write_text(json.dumps(order, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n  [已落盘] {args.json}")

    # 盘中监控的输入：paper_watcher.py 读这份，第二天开盘起盯价
    target = {
        "code": order["code"], "name": order["name"],
        "signal_day": order["signal_day"], "watch_day": None,   # None = 下一个交易日自动认领
        # prev_close 对 watcher 而言是「盯盘日昨收」= 信号日收盘（用来重算挂单价、
        # 估算涨停价），绝不能写信号日前收，否则会把次日涨停价误算低一档。
        "prev_close": order["watch_prev_close"],
        "price_base_close": order["price_base_close"],
        "buy_dip": order["buy_dip"],
        "limit_price": order["limit_price"], "qty_hint": order["qty"],
        "generated_at": order["generated_at"], "done": False, "skipped": False,
        "watch_list": watch_list,   # 盘中观察池；只有 is_order 的那只会成交记账
    }
    target_path = REPO / "data" / "paper_book" / "target.json"
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(json.dumps(target, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"  [已落盘] {target_path.relative_to(REPO)}（明天盘中盯价用）")
    print(f"  观察池 {len(watch_list)} 只（榜单前 {n} 名，只观察不买）")

    # 交易策略推送：出单就是一条策略，按 (signal_day, code) 幂等，重复跑不会刷屏
    from scripts import paper_notify
    paper_notify.emit("order_created", {
        "code": order["code"], "name": order["name"], "signal_day": order["signal_day"],
        "limit_price": order["limit_price"], "price_base_close": order["price_base_close"],
        "buy_dip": buy_dip, "qty": order["qty"], "cash_needed": order["cash_needed"],
        "reason": order["reason"], "watch_list_size": len(watch_list),
    }, dedupe_key=f"{order['signal_day']}:{order['code']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
