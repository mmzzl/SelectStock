"""scripts/paper_notify.py — 影子账号「交易策略」推送的唯一实现。

用户 2026-11-10 22:40 口径：「影子账号本来就是模拟实盘，那么有交易的策略的时候，
本身就可以推送一份到钉钉上。而且之前的那个系统盯盘没啥用」。

为什么单独一个模块（而不是继续用 alert_pusher 的攒批摘要）：
- `alert_pusher.py` 推的是主盯盘约 360 只票的 20 种技术信号，消费 redis `rt:decisions`；
  那条链路 2026-11-10 起已停用，且它推的**不是**影子账号的买卖决策。
- 影子账号盯盘 `paper_watcher.py` 与 redis 零耦合，只请求单票腾讯快照；
  三个落盘点（17:50 出单 / 盘中 / 18:10 结算）都需要推，故抽一个公共出口。

设计约束（全部来自 `config/paper_book_rules.json` 的 `notification` 段，唯一真源）：
- 渠道 `dingtalk` / `ding_ops`，复用 `alert_pusher.resolve_webhook()` 与 `send()`：
  webhook 与加签密钥只存在管理页面的 AES-GCM 密文里，这里不复制第二份。
- **不走** `backend/services/notify_service.emit()`：策略表为空会静默不发
  （`news_service.py` 已踩过这个坑）。
- 幂等：同一 (day, event, dedupe_key) 当天只推一次；减仓事件的 key 带累计比例，
  阶梯升级才算一条新决策。发送失败不写状态，下轮可重试。
- **消息可丢，决策不可丢**：全程 try/except，绝不抛异常中断交易判定或落账。
  委托单 / exit_plan / 账本早已落盘，推送只是「给人看的一份」。

用法：
    python3 scripts/paper_notify.py --dry-run      # 渲染全部事件样例，不发送
    python3 scripts/paper_notify.py --test-send    # 真发一条联调测试消息
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from scripts.paper_book import active_rules          # noqa: E402  唯一真源

EVENT_TITLES = {
    "order_created": "明日委托单",
    "buy_filled": "买入成交",
    "buy_give_up": "放弃买入",
    "order_cancelled": "收盘撤单",
    "exit_plan": "盘中减仓决策",
    "settled": "结算落账",
    "watcher_unhealthy": "盯盘异常告警",
    "watch_signal": "观察票策略",
    "holding_status": "持仓策略状态",
    "fill_correction": "成交更正",
    "exit_plan_preview": "今日出场计划",
    "exit_filled": "卖出成交",
    "entry_plan_preview": "今日买入预案",
    "book_drift_alert": "账本一致性告警",
}

FOOTER = "> 模拟盘 · 口径唯一真源 config/paper_book_rules.json · 只推送，不下单"


def _footer(rules: dict | None = None) -> str:
    """页脚：2026-11-28 起统一附口径 revision（reliability.push_rule_version）。

    真源开关关闭或缺字段时回退到无版本页脚，不破坏旧推送格式。
    """
    cfg = ((rules or {}).get("reliability") or {}).get("push_rule_version") or {}
    if not cfg.get("enabled"):
        return FOOTER
    rev = str((rules or {}).get("revision") or (rules or {}).get("version") or "")
    if not rev:
        return FOOTER
    return FOOTER + f"\n> 口径 revision={rev}"


def today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _num(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _money(v) -> str:
    return f"{_num(v):,.2f}"


def _pct(v) -> str:
    return f"{_num(v):.0%}"


def _cfg(rules: dict | None = None) -> dict:
    r = rules if rules is not None else active_rules()
    return r["notification"]


def render(event: str, payload: dict, rules: dict | None = None) -> tuple[str, str]:
    """纯函数：事件 + 数据 → (标题, markdown 正文)。不读盘、不发网络、不碰行情库。

    数值字段一律走 `_num()`，缺字段或类型异常只显示 0，不让一条格式错误吃掉推送。
    """
    if event not in EVENT_TITLES:
        raise ValueError(f"未知推送事件 {event!r}，只认 {tuple(EVENT_TITLES)}")
    p = payload or {}
    code = str(p.get("code") or "-")
    name = str(p.get("name") or "").strip()
    who = f"{name} {code}".strip()
    day = str(p.get("day") or p.get("signal_day") or today())
    title = f"[影子盘] {EVENT_TITLES[event]} {code if code != '-' else day}"
    lines: list[str] = []

    if event == "order_created":
        dip = _num(p.get("buy_dip"), -0.02)
        lines = [
            f"**买入** {who}（榜单第 1 名）",
            f"挂单价 **{_num(p.get('limit_price')):.2f}** = 信号日收盘 "
            f"{_num(p.get('price_base_close')):.2f} × (1{dip:+.1%})",
            f"数量 {int(_num(p.get('qty')))} 股｜需现金 ¥{_money(p.get('cash_needed'))}",
            f"定价基准日 {day}（盯盘日昨收 = 信号日收盘）",
            "盘中回落到挂单价才算成交；涨停封板买不进；14:57 未触及撤单，不追高",
        ]
        if p.get("reason"):
            lines.append(f"选它的理由：{p['reason']}")

    elif event == "buy_filled":
        lines = [
            f"**成交** {who}",
            f"成交价 {_num(p.get('price')):.2f}｜{int(_num(p.get('qty')))} 股"
            f"｜费用 ¥{_money(p.get('fee'))}",
            f"成本价 {_num(p.get('cost_basis')):.4f}（含买入费用）",
            f"剩余现金 ¥{_money(p.get('cash'))}",
            "持仓期间每轮估算日内目标价，按阶梯分批减仓；止损 -5% / 最多 10 个交易日兜底",
        ]
        if p.get("note"):
            lines.append(f"备注：{p['note']}")

    elif event == "buy_give_up":
        lines = [
            f"**放弃** {who}：{p.get('note') or '未说明原因'}",
            f"委托挂单价 {_num(p.get('limit_price')):.2f}｜当时现价 {_num(p.get('price')):.2f}",
            "按「一字涨停买不进 / 现金不足一手」记错过，不追高、不改价",
        ]

    elif event == "order_cancelled":
        lines = [
            f"**撤单** {who}：{p.get('note') or '收盘未触及，撤单'}",
            f"挂单价 {_num(p.get('limit_price')):.2f}｜当日最高 {_num(p.get('high')):.2f}"
            f" / 最低 {_num(p.get('low')):.2f} / 最后 {_num(p.get('last')):.2f}",
            "复盘留给第二天判断「回落门槛是不是太严」，本日不建仓",
        ]

    elif event == "exit_plan":
        lines = [
            f"**减仓决策** {who}（只算不记账，18:10 结算执行）",
            f"现价 {_num(p.get('price')):.2f}｜保本价 {_num(p.get('breakeven')):.2f}"
            f"｜日内目标价 **{_num(p.get('ceiling')):.2f}**",
            f"已兑现 {_pct(p.get('progress'))} → 累计应卖 {_pct(p.get('target_cum_ratio'))}",
            f"**本次卖 {int(_num(p.get('sell_qty')))} 股**",
            "这是「猜当前这笔上涨还能到多少」的盘中预测，不是看到价格就全卖",
        ]
        if p.get("why"):
            lines.append(f"依据：{p['why']}")

    elif event == "settled":
        lines = [
            f"**结算** {who}｜{p.get('reason') or '出场'}",
            f"成交价 {_num(p.get('price')):.2f}｜卖 {int(_num(p.get('qty')))} 股"
            f"｜本笔盈亏 ¥{_money(p.get('realized'))}",
            f"剩余仓位 {int(_num(p.get('remaining_qty')))} 股｜现金 ¥{_money(p.get('cash'))}",
            "止损 > 止盈 > 到期；卖多少股来自盘中 exit_plan，缺失时用收盘快照按同一函数补算",
        ]

    elif event == "watcher_unhealthy":
        lines = [
            f"**盯盘取价连续失败 {int(_num(p.get('consecutive_failures')))} 次**（约 "
            f"{int(_num(p.get('consecutive_failures'))) * 5} 秒）",
            f"当前委托 {who}｜最后错误：{p.get('last_error') or '腾讯快照无返回'}",
            "主盯盘的 link_watchdog 已停用，本告警由影子账号盯盘自检发出",
            "请检查 DNS / 网络与 `supervisorctl status selectstock-paper-watcher`；"
            "决策已落盘，消息可丢，进程崩溃由 supervisor autorestart 拉起",
        ]

    elif event == "watch_signal":
        dip = _num(p.get("buy_dip"), -0.02)
        lines = [
            f"**观察票** {who}（榜单第 {int(_num(p.get('rank')))} 名）｜"
            f"{p.get('signal') or '触发策略价位'}",
            f"低吸价 {_num(p.get('limit_price')):.2f} = 信号日收盘 × (1{dip:+.1%})"
            f"｜现价 {_num(p.get('price')):.2f}",
            f"按这套策略：{p.get('note') or '见下方说明'}",
            "影子账号单票串行，只有榜单第 1 名会成交记账；本条只作观察，不买、不写账本",
        ]

    elif event == "holding_status":
        held = int(_num(p.get("held_days")))
        cap = int(_num(p.get("max_hold_days"), 10))
        lines = [
            f"**持仓** {who}｜{int(_num(p.get('qty')))} 股",
            f"现价 {_num(p.get('price')):.2f}｜买入价 {_num(p.get('entry')):.2f}"
            f"｜保本价 {_num(p.get('breakeven')):.2f}｜浮动 {_num(p.get('pnl_pct')):+.2f}%",
            f"止损线 {_num(p.get('stop_price')):.2f}｜已持有 {held}/{cap} 个交易日，"
            f"剩 {max(0, cap - held)} 天到期",
            "盘中达保本价后按日内目标价分批减仓；价格达到即成交，止损与 10 日上限始终兜底",
        ]
        if p.get("sellable") is False:
            lines.append("今日买入（A 股 T+1）不可卖出，本条只记录持仓状态；出场盯盘从下一交易日起")

    elif event == "fill_correction":
        lines = [
            f"**更正** {who}｜{day} 那笔成交（⚠️ 非当日新成交，本条只纠错不建仓）",
            f"原推送（作废）：成交价 {_num(p.get('old_price')):.2f}"
            f"｜{int(_num(p.get('old_qty')))} 股｜成本 {_num(p.get('old_cost_basis')):.4f}"
            f"｜现金 ¥{_money(p.get('old_cash'))}",
            f"**更正后**：成交价 {_num(p.get('price')):.2f}"
            f"｜{int(_num(p.get('qty')))} 股｜费用 ¥{_money(p.get('fee'))}"
            f"｜成本 {_num(p.get('cost_basis')):.4f}｜现金 ¥{_money(p.get('cash'))}",
            f"错因：{p.get('reason') or '历史成交数据有误，已按正确口径回填'}",
            f"已同步：{p.get('corrected_files') or '账本与复盘文件'}"
            f"（备份 {p.get('backup') or '见项目目录'}）",
            "请以更正后数据为准；原推送内容不覆盖、不重算历史流水",
        ]
        if p.get("note"):
            lines.append(f"备注：{p['note']}")

    elif event == "exit_plan_preview":
        lines = [
            f"**今日出场计划** {who}｜{day}（盘前静态剧本，非成交、未落账）",
            f"持仓 {int(_num(p.get('qty')))} 股｜买入 {_num(p.get('entry')):.2f}"
            f"｜含费成本 {_num(p.get('cost_basis')):.4f}｜昨收 {_num(p.get('prev_close')):.2f}",
            f"**跌到 {_num(p.get('stop_price')):.2f} → 止损全清**；"
            f"**涨停 {_num(p.get('limit_up')):.2f} 封板 → 全清**（跌停 {_num(p.get('limit_down')):.2f}）",
            f"保本价 {_num(p.get('breakeven')):.4f}（涨过才启动分批）｜预估目标价 "
            f"{_num(p.get('ceiling')):.2f}（近20日振幅 {_num(p.get('amp_pct')):.2f}%"
            f" × 剩余时间 × 强度，还能涨 {_num(p.get('room_pct')):.2f}%）",
        ]
        for step in (p.get("ladder") or []):
            lines.append(
                f"阶梯预演：{_num(step.get('price')):.2f}（{_num(step.get('pct_vs_prev_close')):+.2f}%）"
                f" → 累计卖 {_num(step.get('cum_ratio')):.0%} = {int(_num(step.get('cum_qty')))} 股")
        lines.append(
            f"到期：第 {int(_num(p.get('max_hold_days'), 10))} 个持有交易日"
            f"（约 {p.get('expiry_day') or '见规则'}）收盘全清；"
            f"已持有 {int(_num(p.get('held_days')))} 天")
        lines.append("⚠️ 静态剧本：盘中目标价按真实量价每轮重算，阶梯价会移动；"
                     "止损线 / 保本价 / 涨停 / 到期四条不变")
        if p.get("note"):
            lines.append(f"备注：{p['note']}")

    elif event == "exit_filled":
        lines = [
            f"**卖出成交** {who}｜{day}（盘中触价即落账，非收盘结算）",
            f"成交价 {_num(p.get('price')):.2f}｜卖 {int(_num(p.get('qty')))} 股"
            f"｜原因：{p.get('reason') or '出场'}",
            f"本笔盈亏 ¥{_money(p.get('realized'))}｜剩余 "
            f"{int(_num(p.get('remaining_qty')))} 股｜现金 ¥{_money(p.get('cash'))}",
            "已写 book.jsonl / state.json；18:10 结算幂等复核，当天已有成交绝不重复卖",
        ]
        if p.get("why"):
            lines.append(f"触发依据：{p['why']}")
        if p.get("note"):
            lines.append(f"备注：{p['note']}")

    elif event == "entry_plan_preview":
        watch = p.get("watch_list") or []
        lines = [
            f"**今日买入预案**｜{day}（盘前预演，只说明不落账）",
            f"当日委托单：{p.get('order_code') or '-'}｜挂单价 "
            f"{_num(p.get('order_limit_price')):.2f}（信号日收盘 ×(1{p.get('buy_dip', -0.02):+.1%})）",
            "若持仓今日卖出，从观察池按排名接第一只触及低吸的票",
        ]
        for w in watch[:5]:
            lines.append(f"  #{w.get('rank')} {w.get('code')} 低吸价 "
                         f"{_num(w.get('limit_price')):.2f}"
                         + (" ←当前委托" if w.get("is_order") else ""))
        if p.get("reentry_note"):
            lines.append(f"接续预案：{p['reentry_note']}")
        lines.append("仍是单票串行 / T+1 / 只低吸不追高；当日最多买 1 只")

    elif event == "book_drift_alert":
        lines = [
            f"**账本一致性告警**｜{day}（自检发现漂移，不改账本、不阻断交易）",
            f"检查结果：{p.get('summary') or '发现不一致'}",
        ]
        for item in (p.get("problems") or []):
            lines.append(f"  - {item}")
        lines.append("请人工复核 book.jsonl / state.json / target.json 后再决定是否补记")

    lines.append("")
    lines.append(_footer(rules))
    return title, "\n".join(f"- {x}" if x and not x.startswith((">", "- ")) else x
                            for x in lines)


def _state_file(state_dir: Path | str | None, cfg: dict, day: str) -> Path:
    root = Path(state_dir) if state_dir is not None else REPO / cfg["dedupe"]["state_dir"]
    return root / f"{day}.json"


def _read_state(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8") or "{}")
    except Exception:
        return {}


def _default_send(channel: str, key: str, title: str, text: str) -> bool:
    """懒加载 alert_pusher：它 import redis 总线，放在模块顶层会拖累盯盘启动。"""
    from scripts import alert_pusher as ap
    _name, url, secret = ap.resolve_webhook(channel, key)
    return ap.send(channel, url, secret, title, text)


def emit(event: str, payload: dict, *, rules: dict | None = None, day: str | None = None,
         dedupe_key: str = "", state_dir: Path | str | None = None,
         send_fn=None) -> bool:
    """推一条交易策略。返回是否真的发出；任何异常都吞掉并返回 False。

    `send_fn(channel, key, title, text) -> bool` 可注入，测试不需要真机器人。
    """
    try:
        cfg = _cfg(rules)
        if not cfg.get("enabled"):
            return False
        events = cfg.get("events") or {}
        if event not in events or not events[event]:
            return False
        if event not in EVENT_TITLES:
            raise ValueError(f"事件 {event!r} 在真源里启用但未实现渲染")

        day = day or today()
        key = f"{event}:{dedupe_key}"
        path = _state_file(state_dir, cfg, day)
        sent = _read_state(path)
        if key in sent:
            return False

        title, text = render(event, payload, rules)
        channel, channel_key = cfg["channel"], cfg["channel_key"]
        sender = send_fn or _default_send
        ok = bool(sender(channel, channel_key, title, text))
        if ok and cfg.get("dedupe", {}).get("only_write_on_success", True):
            sent[key] = datetime.now().isoformat(timespec="seconds")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(sent, ensure_ascii=False, indent=1), encoding="utf-8")
        return ok
    except Exception as exc:
        print(f"[paper_notify] 推送失败（不影响交易）：{event} {exc}")
        return False


SAMPLE = {
    "order_created": {"code": "601188", "name": "示例股", "signal_day": "2026-11-10",
                      "limit_price": 4.52, "price_base_close": 4.61, "buy_dip": -0.02,
                      "qty": 6300, "cash_needed": 28490.52, "reason": "榜单第 1 名"},
    "buy_filled": {"code": "601188", "name": "示例股", "price": 4.52, "qty": 6300,
                   "fee": 14.51, "cost_basis": 4.5223, "cash": 34.60, "note": "盘中限价成交"},
    "buy_give_up": {"code": "601188", "name": "示例股", "note": "涨停封板买不进",
                    "limit_price": 4.52, "price": 5.07},
    "order_cancelled": {"code": "601188", "name": "示例股", "limit_price": 4.52,
                        "high": 4.98, "low": 4.60, "last": 4.85},
    "exit_plan": {"code": "601188", "name": "示例股", "price": 4.90, "breakeven": 4.5268,
                  "ceiling": 5.07, "progress": 0.62, "target_cum_ratio": 0.75,
                  "sell_qty": 1500, "why": "量比放大、站上均价线"},
    "settled": {"code": "601188", "name": "示例股", "reason": "止盈", "price": 4.95,
                "qty": 6300, "realized": 2650.13, "remaining_qty": 0, "cash": 28525.12},
    "watcher_unhealthy": {"code": "601188", "name": "示例股", "consecutive_failures": 12,
                          "last_error": "Temporary failure in name resolution"},
    "watch_signal": {"code": "600000", "name": "示例观察票", "rank": 3,
                     "signal": "回落到低吸价", "limit_price": 9.80, "price": 9.76,
                     "buy_dip": -0.02, "note": "按 -2% 低吸口径本可挂单成交"},
    "holding_status": {"code": "601188", "name": "示例股", "qty": 6300, "price": 4.90,
                       "entry": 4.52, "breakeven": 4.5268, "pnl_pct": 8.40,
                       "stop_price": 4.29, "held_days": 2, "max_hold_days": 10},
    "fill_correction": {"code": "601188", "name": "示例股", "day": "2026-11-11",
                        "old_price": 4.15, "old_qty": 6800, "old_cost_basis": 4.1521,
                        "old_cash": 291.01, "price": 4.31, "qty": 6600, "fee": 14.22,
                        "cost_basis": 4.3122, "cash": 64.897,
                        "reason": "集合竞价瞬时虚拟价被误记为成交价，按 9:25 开盘价回填",
                        "corrected_files": "book.jsonl / state.json / intraday / exit_plans",
                        "backup": "backup_20261112_0510/"},
    "exit_plan_preview": {"code": "601188", "name": "示例股", "day": "2026-11-12",
                          "qty": 6600, "entry": 4.31, "cost_basis": 4.3122,
                          "prev_close": 4.29, "limit_up": 4.72, "limit_down": 3.86,
                          "stop_price": 4.0945, "breakeven": 4.3165,
                          "ceiling": 4.5408, "amp_pct": 8.48, "room_pct": 5.85,
                          "held_days": 1, "max_hold_days": 10, "expiry_day": "2026-11-25",
                          "ladder": [
                              {"price": 4.3726, "pct_vs_prev_close": 1.93,
                               "cum_ratio": 0.25, "cum_qty": 1600},
                              {"price": 4.4287, "pct_vs_prev_close": 3.23,
                               "cum_ratio": 0.5, "cum_qty": 3300},
                              {"price": 4.4960, "pct_vs_prev_close": 4.80,
                               "cum_ratio": 0.75, "cum_qty": 4900},
                              {"price": 4.5408, "pct_vs_prev_close": 5.85,
                               "cum_ratio": 1.0, "cum_qty": 6600}],
                          "note": "静态预演，盘中实时重算"},
    "exit_filled": {"code": "601188", "name": "示例股", "day": "2026-11-12",
                    "price": 4.37, "qty": 1600, "reason": "分批止盈",
                    "realized": 88.31, "remaining_qty": 5000, "cash": 7056.90,
                    "why": "目标价 4.54，已兑现 25% → 累计应卖 25%"},
    "entry_plan_preview": {"day": "2026-11-28", "order_code": "603110",
                    "order_limit_price": 14.13, "buy_dip": -0.02,
                    "watch_list": [{"rank": 1, "code": "603110", "limit_price": 14.13, "is_order": True},
                                   {"rank": 2, "code": "603358", "limit_price": 18.60}],
                    "reentry_note": "若今日持仓卖出且 603110 已作废，则接第 2 名触及低吸者"},
    "book_drift_alert": {"day": "2026-11-28", "summary": "现金重放与 state.json 不一致",
                    "problems": ["book.jsonl 重放现金 31462.09 ≠ state.json.cash 31400.00"]},
}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="渲染全部事件样例，不发送")
    ap.add_argument("--test-send", action="store_true", help="真发一条联调测试消息")
    args = ap.parse_args()
    if args.dry_run:
        for event, payload in SAMPLE.items():
            title, text = render(event, payload)
            print(f"\n=== {event} ===\n{title}\n{text}")
        print(f"\n渠道：{_cfg()['channel']} / {_cfg()['channel_key']}（未发送）")
        return 0
    if args.test_send:
        cfg = _cfg()
        ok = emit("order_created", {**SAMPLE["order_created"], "reason": "联调测试消息，非真实委托"},
                  dedupe_key=f"selftest_{datetime.now():%H%M%S}")
        print(f"[paper_notify] 测试推送 {'成功' if ok else '失败'}（渠道 {cfg['channel']}/{cfg['channel_key']}）")
        return 0 if ok else 1
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
