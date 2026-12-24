"""盘前出场计划：把「今天可能涨到哪、跌到哪、各卖多少股」提前算成一张静态剧本。

2026-11-12 05:45 用户口径：策略提前推送，真成交后也推。本脚本由 09:00 cron 调用，
只做**预演与推送**，绝不落账、绝不写决策（盘中 exit_plan 另存同一文件的另一个字段）。

为什么是「静态剧本」而不是挂单价：
  日内目标价 ceiling 盘中每轮按真实量价 / 剩余时间 / 强度因子重算，阶梯价会移动；
  盘前只能给按近 N 日振幅估出来的基准。止损线、保本价、涨停全清、到期全清是硬的。

所有参数（振幅回看、强度因子、阶梯、费率和止损比例）全读
`config/paper_book_rules.json`，不硬编码。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from scripts import paper_book as pb                 # noqa: E402
from scripts import paper_exit_planner as planner    # noqa: E402
from scripts import paper_execution as execution     # noqa: E402
from scripts import paper_notify                    # noqa: E402
from scripts.paper_book import active_rules, load_state  # noqa: E402

EXIT_PLAN_DIR = REPO / "data/paper_book/exit_plans"


def nth_trading_day_after(buy_day: str, n: int) -> str:
    """工作日近似的第 n 个持有交易日（不剔节假日，与 watcher 的文案口径一致）。"""
    d = date.fromisoformat(str(buy_day)[:10])
    count = 0
    while count < n:
        d += timedelta(days=1)
        if d.weekday() < 5:
            count += 1
    return d.isoformat()


def held_trading_days(buy_day: str, day: str) -> int:
    d, end = date.fromisoformat(str(buy_day)[:10]), date.fromisoformat(str(day)[:10])
    n = 0
    while d < end:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def build_preview(h: dict, rules: dict, day: str, *, prev_close: float,
                  amp_pct: float, elapsed: float = 0.0) -> dict:
    """纯函数：持仓 + 昨收 + 近 N 日振幅 → 今日静态出场计划。可注入假规则/假数据。"""
    cfg = rules["exit"]["sizing"]
    s = cfg["strength"]
    fee_pct = float(rules["cost"]["sell_total_pct"])
    floor = float(h["cost_basis"]) / (1.0 - fee_pct)
    stop = float(h["entry"]) * (1.0 + float(rules["exit"]["stop_pct"]))
    lu = round(prev_close * 1.1 + 1e-9, 2)
    ld = round(prev_close * 0.9 + 1e-9, 2)

    # 盘前无均价线（below_avg_mult）、量比中性、无冲高回落，剩余时间接近 1
    factor = max(float(s["factor_min"]), min(float(s["factor_max"]),
                 1.0 * 1.0 * float(s["below_avg_mult"]) * 1.0))
    time_left = max(float(cfg["min_time_left"]), 1.0 - max(0.0, min(1.0, elapsed)))
    room = (float(amp_pct) / 100.0) * time_left * factor
    ceiling = min(lu, prev_close * (1.0 + room))

    orig = int(h.get("orig_qty") or h["qty"])
    lot = int(cfg["lot"])
    span = max(ceiling - floor, 0.0)
    ladder = []
    for step in cfg["ladder"]:
        p, cum = float(step["max_progress"]), float(step["cum_ratio"])
        px = ceiling if p >= 1.0 else floor + p * span
        ladder.append({
            "progress": p, "price": round(px, 4),
            "pct_vs_prev_close": round((px / prev_close - 1) * 100, 2),
            "cum_ratio": cum, "cum_qty": int(orig * cum) // lot * lot,
            "label": step.get("label", ""),
        })

    cap = int(rules["exit"]["max_hold_trading_days"])
    held = held_trading_days(h["buy_date"], day)
    return {
        "day": day, "code": str(h["code"]), "name": h.get("name", ""),
        "qty": int(h["qty"]), "orig_qty": orig,
        "entry": float(h["entry"]), "cost_basis": float(h["cost_basis"]),
        "buy_date": str(h["buy_date"]), "prev_close": round(prev_close, 4),
        "limit_up": lu, "limit_down": ld,
        "stop_price": round(stop, 4), "breakeven": round(floor, 4),
        "amp_pct": round(float(amp_pct), 3), "room_pct": round(room * 100, 3),
        "strength_factor": round(factor, 3), "time_left": round(time_left, 3),
        "ceiling": round(ceiling, 4), "ladder": ladder,
        "held_days": held, "max_hold_days": cap,
        "expiry_day": nth_trading_day_after(h["buy_date"], cap),
        "rule_version": rules.get("version"),
        "computed_at": datetime.now().isoformat(timespec="seconds"),
        "note": "静态预演：盘中目标价按真实量价实时重算，阶梯价会移动；止损线/保本价/涨停/到期不变",
    }


def preview_payload(p: dict) -> dict:
    return {k: p.get(k) for k in (
        "code", "name", "day", "qty", "entry", "cost_basis", "prev_close",
        "limit_up", "limit_down", "stop_price", "breakeven", "ceiling",
        "amp_pct", "room_pct", "ladder", "held_days", "max_hold_days",
        "expiry_day")}


def _read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8") or "{}")
    except Exception:
        return {}


def build_entry_plan(rules: dict, day: str, *, state_dir: Path | None = None,
                     send_fn=None) -> dict | None:
    """2026-11-28：盘前买入预案（entry_plan_preview），只预演不落账。

    读 target.json 的委托单与观察池，说明「若今日持仓卖出，按排名接第一只触及
    低吸的票」。真正选票仍在盘中由 paper_reentry 按实时快照判定，这里只列预案。
    接续开关关闭时直接跳过，不推无意义消息。
    """
    cfg = (rules.get("entry") or {}).get("reentry_after_sell") or {}
    if not cfg.get("enabled"):
        return None
    tgt = _read_json(REPO / "data" / "paper_book" / "target.json")
    watch = list(tgt.get("watch_list") or [])
    if not watch:
        return None
    order_code = str(tgt.get("code") or "")
    st = load_state()
    holding_code = str((st.get("holding") or {}).get("code") or "")

    plan = {
        "day": day,
        "order_code": order_code,
        "order_limit_price": tgt.get("limit_price"),
        "buy_dip": tgt.get("buy_dip", rules["entry"]["buy_dip"]),
        "holding_code": holding_code,
        "watch_list": [
            {"rank": w.get("rank"), "code": w.get("code"),
             "name": w.get("name", ""), "limit_price": w.get("limit_price"),
             "is_order": str(w.get("code")) == order_code}
            for w in watch[:int(rules["watch_scope"]["observe_top_n"])]
        ],
    }
    if order_code == holding_code and holding_code:
        plan["reentry_note"] = (
            f"当日委托单 {order_code} 就是持仓票，卖出后不买回自己；"
            f"改从观察池第 2 名起按排名接第一只触及低吸的票")
    else:
        plan["reentry_note"] = (
            "若持仓今日卖出且当日委托已了结，从观察池按排名接第一只触及低吸的票；"
            "仍是单票串行 / T+1 / 当日最多买 1 只")

    ok = paper_notify.emit("entry_plan_preview", plan, rules=rules, day=day,
                           dedupe_key=f"{day}:entry_plan", state_dir=state_dir,
                           send_fn=send_fn)
    print(f"[盘前计划] 买入预案推送 {'成功' if ok else '失败（不阻断）'}：{day}")
    return plan


def run(day: str, *, dry_run: bool = False, state_dir: Path | None = None,
        send_fn=None) -> dict | None:
    rules = active_rules()
    st = load_state()
    h = st.get("holding")
    if not h:
        print("[盘前计划] 空仓，无出场计划")
        return None
    if not execution.sell_watch_started(h, rules, day=day):
        print(f"[盘前计划] {h['code']} 买入当日（A 股 T+1）不可卖，不推计划")
        return None

    start = (date.fromisoformat(day) - timedelta(days=90)).isoformat()
    bdf = pb.bars([h["code"]], start, day)
    bdf = bdf[bdf["date"] < day].sort_values("date")
    if bdf.empty:
        raise RuntimeError(f"找不到 {h['code']} 在 {day} 之前的日线，无法算昨收")
    prev_close = float(bdf.iloc[-1]["close"])
    amp_pct = planner.recent_amplitude(str(h["code"]), day, rules)
    preview = build_preview(h, rules, day, prev_close=prev_close, amp_pct=amp_pct)

    print(json.dumps(preview, ensure_ascii=False, indent=1))
    if dry_run:
        return preview

    EXIT_PLAN_DIR.mkdir(parents=True, exist_ok=True)
    path = EXIT_PLAN_DIR / f"{day}.json"
    cur = _read_json(path)
    cur.update({"date": day, "code": str(h["code"]), "preview": preview,
                "preview_updated_at": datetime.now().isoformat(timespec="seconds")})
    path.write_text(json.dumps(cur, ensure_ascii=False, indent=1), encoding="utf-8")

    ok = paper_notify.emit("exit_plan_preview", preview_payload(preview), rules=rules,
                           day=day, dedupe_key=f"{day}:{h['code']}",
                           state_dir=state_dir, send_fn=send_fn)
    print(f"[盘前计划] 推送 {'成功' if ok else '失败（不阻断）'}：{day} {h['code']}")
    return preview


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--day", default=date.today().isoformat(), help="盯盘日 YYYY-MM-DD")
    ap.add_argument("--dry-run", action="store_true", help="只算不写盘、不推送")
    ap.add_argument("--no-entry-plan", action="store_true", help="只推出场计划，不推买入预案")
    args = ap.parse_args()
    rules = active_rules()
    # 2026-11-28：09:00 同时出买入预案（卖出日的接续计划），再出出场计划。
    # 两者独立推送，互不影响；任一失败都不阻断。
    if not args.dry_run and not args.no_entry_plan:
        try:
            build_entry_plan(rules, args.day)
        except Exception as e:
            print(f"[盘前计划] 买入预案异常（不阻断出场计划）：{e}")
    run(args.day, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
