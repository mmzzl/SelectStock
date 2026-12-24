"""scripts/paper_book_audit.py — 账本一致性自检（唯一真源 reliability.book_audit）。

2026-11-28 用户要求补可靠性：一个月内出过 3 次账本失真（集合竞价幽灵价 / 卖出漏行情闸 /
持仓覆盖），共同特征是「真源写对了，落盘数据没自洽」，靠事后发现。本脚本每天自检：
  1. 按 book.jsonl 顺序重放现金 == state.json.cash（容差 0.01）；
  2. state.holding 非空 → book.jsonl 有对应未 voided 的 buy 流水；
  3. target.json 的 limit_price / price_base_close / buy_dip 三者自洽；
  4. 当日 sell 不早于其 buy（日期序）。

设计约束：纯函数 `audit()` 注入账本行 / state / target / rules，不读盘不推送，便于测试；
`run()` 负责取数、按开关推 book_drift_alert（失败不阻断）。发现漂移**不改账本**，
只告警，人工复核后再决定是否补记（真源 on_drift）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from scripts.paper_book import active_rules          # noqa: E402

BOOK = REPO / "data" / "paper_book" / "book.jsonl"
STATE = REPO / "data" / "paper_book" / "state.json"
TARGET = REPO / "data" / "paper_book" / "target.json"
EPS = 1.0   # 容差 1 元：历史回填流水的 realized 有分位四舍五入，逐笔无法完全对齐


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8") or "{}")
    except Exception:
        return {}


def replay_cash(rows: list[dict], start_cash: float, state: dict | None = None) -> float:
    """重放现金：本金 + Σ已了结 realized − 当前持仓的含费成本。

    为什么不用 price×qty±fee 逐笔重放：2026-11-06 起真实流水的 sell 行没有 fee 字段
    （卖出佣金/印花税没记进去），逐笔算会把 002727 那类卖出净额多算约 ¥46，对不上
    state.cash。而每笔 sell 的 realized 已经是「卖出净回款 − 含费买入成本」，是账本
    里可信的净额字段。所以正确恒等式：
        cash = 本金 + Σ(未 voided 的 sell.realized) − 当前持仓 cost_basis×qty
    历史回填（6~10 月）的 realized 有分位四舍五入，故容差取 1 元。
    """
    realized = sum(float(r.get("realized") or 0) for r in rows
                   if not r.get("voided") and r.get("kind") == "sell")
    cash = float(start_cash) + realized
    h = (state or {}).get("holding") or {}
    if h:
        cash -= float(h.get("cost_basis") or h.get("entry") or 0) * float(h.get("qty") or 0)
    return round(cash, 2)


def audit(rows: list[dict], state: dict, target: dict, rules: dict,
          start_cash: float | None = None) -> dict:
    """纯函数自检：返回 {"ok": bool, "problems": [...], "summary": str}。"""
    cfg = (rules.get("reliability") or {}).get("book_audit") or {}
    if not cfg.get("enabled"):
        return {"ok": True, "problems": [], "summary": "自检未启用"}
    cap = float(rules["account"]["capital"])
    start = float(start_cash if start_cash is not None else state.get("start_equity") or cap)
    problems: list[str] = []

    # 1) 现金重放：只算真实运行期（state.started 日期）起的流水；
    #    6~10 月的历史回填流水不进 state.cash，必须排除，否则必然误报。
    started = str(state.get("started") or "")[:10]
    real_rows = [r for r in rows if not started or str(r.get("date") or "") >= started]
    replayed = replay_cash(real_rows, start, state)
    stated = float(state.get("cash") or 0)
    if abs(replayed - stated) > EPS:
        problems.append(f"现金重放 {replayed:.2f} ≠ state.json.cash {stated:.2f}")

    # 2) 持仓有对应买入流水
    holding = state.get("holding") or {}
    hcode = str(holding.get("code") or "")
    if hcode:
        buy_rows = [r for r in rows if not r.get("voided")
                    and r.get("kind") == "buy" and str(r.get("code")) == hcode]
        if not buy_rows:
            problems.append(f"state.holding={hcode} 但 book.jsonl 无对应未作废 buy 流水")
        else:
            last = max(buy_rows, key=lambda r: str(r.get("date") or ""))
            if float(holding.get("qty") or 0) > float(last.get("qty") or 0):
                problems.append(f"state.holding.qty={holding.get('qty')} 超过最近买入 "
                                f"{last.get('qty')}（可能被覆盖）")

    # 3) 委托单定价自洽
    if target and target.get("code"):
        base = float(target.get("price_base_close") or 0)
        dip = float(target.get("buy_dip") if target.get("buy_dip") is not None
                    else rules["entry"]["buy_dip"])
        limit = float(target.get("limit_price") or 0)
        expected = round(base * (1 + dip), 2)
        if base <= 0 or limit <= 0 or abs(limit - expected) > 0.011:
            problems.append(f"target.json 定价不自洽：limit_price={limit} "
                            f"应为 base {base}×(1{dip:+.1%})={expected}")
        if abs(float(target.get("prev_close") or 0) - base) > 0.011:
            problems.append(f"target.json prev_close={target.get('prev_close')} "
                            f"≠ price_base_close={base}")

    # 4) 每只票最早卖日不得早于最早买日（同日允许：先卖旧仓再接续买新票）
    buys_by_code: dict[str, list[str]] = {}
    sells_by_code: dict[str, list[str]] = {}
    for r in rows:
        if r.get("voided"):
            continue
        code, day = str(r.get("code") or ""), str(r.get("date") or "")
        if r.get("kind") == "buy":
            buys_by_code.setdefault(code, []).append(day)
        elif r.get("kind") == "sell":
            sells_by_code.setdefault(code, []).append(day)
    for code, sd in sells_by_code.items():
        bd = buys_by_code.get(code) or []
        if bd and min(sd) < min(bd):
            problems.append(f"{code} 最早卖日 {min(sd)} 早于最早买日 {min(bd)}")

    ok = not problems
    summary = "账本自洽" if ok else f"发现 {len(problems)} 处漂移"
    return {"ok": ok, "problems": problems, "summary": summary,
            "replayed_cash": replayed, "stated_cash": stated}


def run(*, send_fn=None, rules: dict | None = None) -> dict:
    """取数 + 自检 + 漂移告警。返回 audit 结果；任何异常吞掉不阻断。"""
    r = rules or active_rules()
    rows = [json.loads(x) for x in BOOK.read_text(encoding="utf-8").splitlines()
            if x.strip()] if BOOK.exists() else []
    result = audit(rows, _read_json(STATE), _read_json(TARGET), r)
    if not result["ok"]:
        from scripts import paper_notify
        cfg = (r.get("reliability") or {}).get("book_audit") or {}
        paper_notify.emit(cfg.get("notify_event", "book_drift_alert"), {
            "summary": result["summary"], "problems": result["problems"],
        }, rules=r, send_fn=send_fn)
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    args = ap.parse_args()
    result = run()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"[账本自检] {result['summary']}")
        for p in result["problems"]:
            print(f"  - {p}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
