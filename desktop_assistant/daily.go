package main

import (
	"fmt"
	"strings"
	"time"
)

// dailyTask is a fixed-time routine the assistant performs on trading weekdays
// without being asked. Its content is grounded in the live read-only snapshot
// and authoritative rules; it never places orders or modifies anything. When a
// real-account snapshot is available (EastMoney), briefings describe the user's
// actual holdings first; the paper book is only mentioned as 纸面策略.
type dailyTask struct {
	Key    string
	At     string // "HH:MM" in local time
	Title  string
	Level  string
	Advice string
	build  func(s *Snapshot, rules ruleDigest, book EMPositionBook) string
}

// realBreakevenGap renders "回本价 x（距现价 ±y%）" for each real position.
func realBreakevenGap(b EMPositionBook) string {
	var parts []string
	for _, p := range b.Positions {
		if p.Price > 0 && p.Cost > 0 {
			parts = append(parts, fmt.Sprintf("%s 回本价 %.3f（距现价 %+.2f%%）",
				p.Code, p.Cost, (p.Cost/p.Price-1)*100))
		}
	}
	if len(parts) == 0 {
		return ""
	}
	return strings.Join(parts, "；") + "。"
}

var dailyTasks = []dailyTask{
	{
		Key: "premarket", At: "08:50", Title: "盘前简报", Level: "info",
		Advice: "开盘前先看实盘持仓与回本价；纸面策略的委托价以 range_pricing 实时估值为准。",
		build: func(s *Snapshot, rules ruleDigest, book EMPositionBook) string {
			if !book.UpdatedAt.IsZero() {
				var b strings.Builder
				b.WriteString(realBriefLine(book, false))
				b.WriteString(realBreakevenGap(book))
				if s.Order.Code != "" {
					fmt.Fprintf(&b, " 纸面策略今日委托 %s 限价 %.2f 元 %d 股。", s.Order.Code, s.Order.LimitPrice, s.Order.Qty)
				} else if s.Target.Code != "" {
					fmt.Fprintf(&b, " 纸面策略盯价目标 %s 低吸 %.2f 元。", s.Target.Code, s.Target.LimitPrice)
				}
				if s.News.Counts.Risk > 0 {
					fmt.Fprintf(&b, " 消息面风险 %d 条，留意公告。", s.News.Counts.Risk)
				}
				return b.String()
			}
			var b strings.Builder
			h := s.State.Holding
			if h.Qty > 0 {
				amt, pct := s.PnL()
				fmt.Fprintf(&b, "持仓 %s %d 股，浮盈 %+.2f 元 (%+.2f%%)；", h.Code, h.Qty, amt, pct)
			} else {
				b.WriteString("当前空仓；")
			}
			fmt.Fprintf(&b, "可用现金 ¥%.2f。", s.State.Cash)
			if s.Order.Code != "" {
				fmt.Fprintf(&b, " 今日委托 %s 限价 %.2f 元 %d 股。", s.Order.Code, s.Order.LimitPrice, s.Order.Qty)
			} else if s.Target.Code != "" {
				fmt.Fprintf(&b, " 盯价目标 %s 低吸 %.2f 元。", s.Target.Code, s.Target.LimitPrice)
			}
			if s.News.Counts.Risk > 0 {
				fmt.Fprintf(&b, " 消息面风险 %d 条，留意公告。", s.News.Counts.Risk)
			}
			return b.String()
		},
	},
	{
		Key: "open", At: "09:25", Title: "开盘核对", Level: "info",
		Advice: "集合竞价 9:25 按开盘价统一撮合；实盘持仓先核对现价与回本价距离。",
		build: func(s *Snapshot, rules ruleDigest, book EMPositionBook) string {
			if !book.UpdatedAt.IsZero() {
				var b strings.Builder
				b.WriteString(realBriefLine(book, true))
				b.WriteString(realBreakevenGap(book))
				if s.Order.Code != "" {
					fmt.Fprintf(&b, " 纸面策略委托 %s 限价 %.2f 元，留意 9:25 开盘价是否成交或继续有效。", s.Order.Code, s.Order.LimitPrice)
				}
				return b.String()
			}
			var b strings.Builder
			if s.Order.Code != "" {
				fmt.Fprintf(&b, "委托 %s 限价 %.2f 元，留意 9:25 开盘价是否成交或继续有效；", s.Order.Code, s.Order.LimitPrice)
			}
			h := s.State.Holding
			if h.Qty > 0 && s.HasQuote {
				amt, pct := s.PnL()
				stopPct := rules.Exit.StopPct
				if stopPct >= 0 {
					stopPct = -0.05
				}
				stopPrice := h.CostBasis * (1 + stopPct)
				fmt.Fprintf(&b, "持仓 %s 现价 %.2f，浮盈 %+.2f 元 (%+.2f%%)，止损价 %.2f。",
					h.Code, s.Quote.Price, amt, pct, stopPrice)
			} else if h.Qty > 0 {
				fmt.Fprintf(&b, "持仓 %s %d 股，实时行情暂未取到。", h.Code, h.Qty)
			} else {
				b.WriteString("空仓待命中。")
			}
			return b.String()
		},
	},
	{
		Key: "midday", At: "11:35", Title: "午间小结", Level: "info",
		Advice: "实盘口径：回到成本价（含费保本）附近减亏了结、不割肉；纸面策略按 -5% 止损与保本止盈规则。",
		build: func(s *Snapshot, rules ruleDigest, book EMPositionBook) string {
			if !book.UpdatedAt.IsZero() {
				return "上午收盘：" + realBriefLine(book, true) + realBreakevenGap(book)
			}
			h := s.State.Holding
			if h.Qty <= 0 {
				return "上午收盘，当前空仓；下午留意委托与低吸区间。"
			}
			amt, pct := s.PnL()
			q := ""
			if s.HasQuote {
				q = fmt.Sprintf("现价 %.2f，", s.Quote.Price)
			}
			return fmt.Sprintf("上午收盘：持仓 %s %s浮盈 %+.2f 元 (%+.2f%%)，现金 ¥%.2f。",
				h.Code, q, amt, pct, s.State.Cash)
		},
	},
	{
		Key: "tail", At: "14:50", Title: "尾盘提醒", Level: "warn",
		Advice: "实盘关注是否回到回本价；纸面止损挂单 14:57 未触及按现价兜底、不跨日。",
		build: func(s *Snapshot, rules ruleDigest, book EMPositionBook) string {
			if !book.UpdatedAt.IsZero() {
				return "临近收盘：" + realBriefLine(book, true) + realBreakevenGap(book) + " 纸面策略的止损/到期仓位由主链路 14:57 兜底处理。"
			}
			h := s.State.Holding
			if h.Qty <= 0 {
				return "临近尾盘，当前空仓；今日无持仓需 14:57 兜底处理。"
			}
			amt, pct := s.PnL()
			stopPct := rules.Exit.StopPct
			if stopPct >= 0 {
				stopPct = -0.05
			}
			stopPrice := h.CostBasis * (1 + stopPct)
			return fmt.Sprintf("临近 14:57：持仓 %s 浮盈 %+.2f 元 (%+.2f%%)，止损价 %.2f；请核对挂单与到期情况。",
				h.Code, amt, pct, stopPrice)
		},
	},
	{
		Key: "close", At: "15:10", Title: "收盘日报", Level: "info",
		Advice: "实盘持仓以东方财富客户端为准；纸面策略流水可到控制台核对。我这边只读播报、不碰账本。",
		build: func(s *Snapshot, rules ruleDigest, book EMPositionBook) string {
			if !book.UpdatedAt.IsZero() {
				var b strings.Builder
				b.WriteString(realBriefLine(book, true))
				b.WriteString(realBreakevenGap(book))
				if len(s.Ledger) > 0 {
					r := s.Ledger[0]
					if strings.HasPrefix(r.Date, time.Now().Format("2006-01-02")) {
						fmt.Fprintf(&b, " 纸面策略今日成交 %s %s %.2f×%d。", r.Code, r.Action, r.Price, r.Qty)
					}
				}
				if s.Order.Code != "" {
					fmt.Fprintf(&b, " 纸面策略明日委托 %s 限价 %.2f 元。", s.Order.Code, s.Order.LimitPrice)
				}
				return b.String()
			}
			var b strings.Builder
			h := s.State.Holding
			if h.Qty > 0 {
				amt, pct := s.PnL()
				fmt.Fprintf(&b, "收盘持仓 %s %d 股，浮盈 %+.2f 元 (%+.2f%%)；", h.Code, h.Qty, amt, pct)
			} else {
				b.WriteString("收盘空仓；")
			}
			fmt.Fprintf(&b, "现金 ¥%.2f。", s.State.Cash)
			if len(s.Ledger) > 0 {
				r := s.Ledger[0]
				if strings.HasPrefix(r.Date, time.Now().Format("2006-01-02")) {
					fmt.Fprintf(&b, " 今日成交 %s %s %.2f×%d。", r.Code, r.Action, r.Price, r.Qty)
				}
			}
			if s.Order.Code != "" {
				fmt.Fprintf(&b, " 明日委托 %s 限价 %.2f 元。", s.Order.Code, s.Order.LimitPrice)
			}
			return b.String()
		},
	},
	{
		Key: "review", At: "18:30", Title: "每日自检", Level: "info",
		Advice: "真源口径有变动时请改 paper_book_rules.json；长期记忆存于本机 memory.json，重启不丢。",
		build: func(s *Snapshot, rules ruleDigest, book EMPositionBook) string {
			realPart := "实盘缓存未接入"
			if !book.UpdatedAt.IsZero() {
				realPart = fmt.Sprintf("实盘 %d 只，OCR 更新 %s", len(book.Positions), book.UpdatedAt.Format("01-02 15:04"))
			}
			return fmt.Sprintf("%s；真源 version %s / %s，8010 %s，记忆与日程已落盘；今天辛苦啦～",
				realPart, rules.Version, rules.Revision, map[bool]string{true: "在线", false: "离线"}[s.APIOnline])
		},
	},
}

// dailyScheduler emits each fixed-time routine once per local trading weekday.
// Completion is persisted in Memory.DailyDone, so restarts never duplicate or
// lose a day's briefing.
type dailyScheduler struct{}

// due keeps the paper-only signature for callers without a real book.
func (dailyScheduler) due(now time.Time, s *Snapshot, rules ruleDigest, mem *Memory) []ProactiveEvent {
	return dailyScheduler{}.dueWithBook(now, s, rules, mem, EMPositionBook{})
}

// dueWithBook prefers the real-account snapshot when one is available.
func (dailyScheduler) dueWithBook(now time.Time, s *Snapshot, rules ruleDigest, mem *Memory, book EMPositionBook) []ProactiveEvent {
	if now.Weekday() == time.Saturday || now.Weekday() == time.Sunday {
		return nil
	}
	if !s.APIOnline {
		return nil
	}
	day := now.Format("2006-01-02")
	var out []ProactiveEvent
	for _, task := range dailyTasks {
		var hh, mm int
		if _, err := fmt.Sscanf(task.At, "%d:%d", &hh, &mm); err != nil {
			continue
		}
		scheduled := time.Date(now.Year(), now.Month(), now.Day(), hh, mm, 0, 0, now.Location())
		// Trigger within a 20-minute window; don't replay stale tasks after a
		// late start or long downtime. Windows don't overlap across tasks.
		if now.Before(scheduled) || now.After(scheduled.Add(20*time.Minute)) {
			continue
		}
		key := "daily:" + day + "|" + task.Key
		if mem.hasDailyDone(key) {
			continue
		}
		mem.markDailyDone(key)
		body := ""
		if task.build != nil {
			body = task.build(s, rules, book)
		}
		out = append(out, ProactiveEvent{
			Key:    key,
			Level:  task.Level,
			Title:  task.Title,
			Body:   body,
			Advice: task.Advice,
		})
	}
	return out
}
