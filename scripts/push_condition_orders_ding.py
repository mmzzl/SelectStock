#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
推送智能条件单清单到钉钉（ding_ops），供用户照着在东方财富 App 手动挂单。

输入：data/paper_book/smart_condition_orders_real.json（由 smart_condition_orders.py --account real 生成）
通道：复用 scripts/alert_pusher.py 的 resolve_webhook() / send()，webhook 与加签密钥只存加密配置，
      不复制第二份。渠道/事件白名单以 config/paper_book_rules.json 的 notification 段为真源。

为什么单独脚本：这是「真实资金账户手动挂单提醒」，不是影子账号模拟盘的交易事件，
不进 paper_notify.py 的 12 种事件白名单（那些是模拟盘事件的幂等推送），故独立一个出口。
幂等：按天去重（同一天同一账户只推一次），避免重复刷屏；--force 可强制重推。

用法：
    python3 scripts/push_condition_orders_ding.py --dry-run    # 预览渲染内容，不发送
    python3 scripts/push_condition_orders_ding.py              # 真发（按天幂等）
    python3 scripts/push_condition_orders_ding.py --force      # 强制重推
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

SRC = REPO / "data" / "paper_book" / "smart_condition_orders_real.json"
STATE_DIR = REPO / "data" / "paper_book" / "notify_state"

TITLE = "智能条件单 · 真实账户挂单清单"


def _fmt_price(v) -> str:
    if v is None:
        return "-"
    return f"{v:.3f}" if abs(v) < 1 else f"{v:.2f}"


def render(payload: dict) -> str:
    """条件单 JSON → 钉钉 markdown 正文（表格，供照着挂单）。"""
    lines = []
    lines.append(f"### {TITLE}\n")
    lines.append(f"> {payload.get('account_label', '')}　生成 {payload.get('generated_at', '')}\n")
    lines.append("> ⚠️ 仅参数建议，**未提交任何委托**，请自行核对后挂单。\n")

    groups = payload.get("groups", [])
    sell = groups[0]["orders"] if len(groups) > 0 else []
    buy = groups[1]["orders"] if len(groups) > 1 else []
    buy_skip = groups[1].get("skip_reason") if len(groups) > 1 else ""

    if sell:
        lines.append("#### 卖出 · 回本减亏（不割肉）\n")
        lines.append("| 标的 | 代码 | 触发价(≥) | 委托价 | 数量 | 类型 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for o in sell:
            od = o["order"]
            lines.append(
                f"| {o.get('name', '')} | {o['code']} | {_fmt_price(o['monitor']['price'])} | "
                f"{_fmt_price(od['price'])} | {od['qty']} | 定价卖出单 |"
            )
        lines.append("")

    if buy:
        lines.append("#### 买入 · 回落低吸\n")
        lines.append("| 标的 | 代码 | 触发价(≤) | 委托价 | 数量 | 类型 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for o in buy:
            od = o["order"]
            lines.append(
                f"| {o.get('name', '')} | {o['code']} | {_fmt_price(o['monitor']['price'])} | "
                f"{_fmt_price(od['price'])} | {od['qty']} | 定价买入单 |"
            )
        lines.append("")
    elif buy_skip:
        lines.append(f"#### 买入 · 跳过\n> {buy_skip}\n")

    lines.append("---")
    lines.append("填写路径：个股页 → 功能列表 → 智能条件单 → 定价买入单/卖出单 → 填监控价/委托价/数量/期限 → 提交。")
    return "\n".join(lines)


def _state_file(day: str) -> Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return STATE_DIR / f"cond_orders_{day}.json"


def _already_sent(day: str) -> bool:
    p = _state_file(day)
    if not p.exists():
        return False
    try:
        return bool(json.loads(p.read_text(encoding="utf-8")).get("sent"))
    except Exception:
        return False


def _mark_sent(day: str) -> None:
    _state_file(day).write_text(
        json.dumps({"sent": True, "at": datetime.now().isoformat(timespec="seconds")},
                   ensure_ascii=False, indent=1),
        encoding="utf-8",
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="推送智能条件单清单到钉钉")
    ap.add_argument("--dry-run", action="store_true", help="只渲染预览，不发送")
    ap.add_argument("--force", action="store_true", help="忽略当天幂等，强制重推")
    args = ap.parse_args()

    if not SRC.exists():
        print(f"[错误] 清单不存在：{SRC}；请先跑 smart_condition_orders.py --account real", file=sys.stderr)
        return 2
    payload = json.loads(SRC.read_text(encoding="utf-8"))
    text = render(payload)

    if args.dry_run:
        print("=" * 72)
        print(f"标题: {TITLE}")
        print("=" * 72)
        print(text)
        return 0

    day = datetime.now().strftime("%Y-%m-%d")
    if not args.force and _already_sent(day):
        print(f"[跳过] 今天（{day}）已推送过条件单清单；要重推加 --force")
        return 0

    from scripts import alert_pusher as ap_mod
    from scripts.paper_book import active_rules
    cfg = active_rules()["notification"]
    channel, key = cfg["channel"], cfg["channel_key"]
    _name, url, secret = ap_mod.resolve_webhook(channel, key)
    ok = ap_mod.send(channel, url, secret, TITLE, text)
    if ok:
        _mark_sent(day)
        print(f"[成功] 已推送条件单清单到钉钉 {channel}/{key}（{day}）")
    else:
        print("[失败] 钉钉推送失败，未写幂等状态，可重试", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
