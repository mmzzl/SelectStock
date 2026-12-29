package main

import (
	"fmt"
	"strings"
)

// Real-first account helpers. The user's actual brokerage account (EastMoney,
// read-only OCR snapshot overlaid with live Tencent quotes) is the primary
// account the assistant watches and talks about. The SelectStock paper book
// (¥25,000 shadow account) is only a strategy reference and is always labelled
// as 纸面 when it is mentioned.

// realBook returns the latest EastMoney real-account snapshot when available.
func (a *Assistant) realBook() (EMPositionBook, bool) {
	if a == nil || a.em == nil {
		return EMPositionBook{}, false
	}
	b := a.em.Current()
	if b.UpdatedAt.IsZero() {
		return EMPositionBook{}, false
	}
	return b, true
}

// TotalPnLPct is the unrealized PnL as a percentage of cost basis.
func (b EMPositionBook) TotalPnLPct() float64 {
	cost := b.MarketValue - b.TotalPnL
	if cost <= 0 {
		return 0
	}
	return b.TotalPnL / cost * 100
}

func bookLiveStamp(b EMPositionBook) string {
	stamp := "持仓 OCR " + b.UpdatedAt.Format("01-02 15:04")
	if !b.LiveAt.IsZero() {
		stamp += " · 行情 " + b.LiveAt.Format("15:04:05")
	}
	return stamp
}

// realBubbleLine is the collapsed-bubble status for the real account. It
// returns "" when no real snapshot is cached so callers can fall back.
func (a *Assistant) realBubbleLine() string {
	b, ok := a.realBook()
	if !ok {
		return ""
	}
	if len(b.Positions) == 0 {
		return fmt.Sprintf("实盘空仓 · 总资产 ¥%.0f", b.TotalAssets)
	}
	parts := make([]string, 0, len(b.Positions))
	for _, p := range b.Positions {
		parts = append(parts, fmt.Sprintf("%s%+.1f%%", p.Code, p.PnLPct))
	}
	day := ""
	if b.DayPnL != 0 {
		day = fmt.Sprintf(" 今日%+.0f", b.DayPnL)
	}
	return fmt.Sprintf("实盘 ¥%.0f%s · %s", b.TotalAssets, day, strings.Join(parts, " "))
}

// realOverviewLines builds the compact real-account block for the expanded UI.
func (a *Assistant) realOverviewLines() []string {
	b, ok := a.realBook()
	if !ok {
		return nil
	}
	out := []string{fmt.Sprintf("实盘（东方财富 · %s）", bookLiveStamp(b))}
	out = append(out, fmt.Sprintf("总资产 ¥%.2f  市值 ¥%.2f  可用 ¥%.2f",
		b.TotalAssets, b.MarketValue, b.Cash))
	out = append(out, fmt.Sprintf("持仓盈亏 %+.2f (%+.2f%%)  当日 %+.2f",
		b.TotalPnL, b.TotalPnLPct(), b.DayPnL))
	if len(b.Positions) == 0 {
		out = append(out, "当前空仓")
	}
	for _, p := range b.Positions {
		name := p.Name
		if name != "" {
			name = " " + name
		}
		out = append(out, fmt.Sprintf("· %s%s %d股  现价 %.3f  成本 %.3f  %+.2f%%",
			p.Code, name, p.Qty, p.Price, p.Cost, p.PnLPct))
	}
	if a.em != nil {
		out = append(out, a.em.tOverviewLines(b)...)
	}
	return out
}

// paperLine is the one-line paper-book (shadow account) reference, always
// labelled 纸面策略 so it can never be mistaken for real holdings.
func (a *Assistant) paperLine(s *Snapshot) string {
	if s == nil || !s.APIOnline {
		return ""
	}
	h := s.State.Holding
	if h.Qty > 0 {
		amt, pct := s.PnL()
		return fmt.Sprintf("纸面策略 ¥25000 影子账号：持仓 %s %d股 %+.2f元 (%+.2f%%)",
			h.Code, h.Qty, amt, pct)
	}
	return fmt.Sprintf("纸面策略 ¥25000 影子账号：空仓，现金 ¥%.2f", s.State.Cash)
}

// realBriefLine describes the real positions in one sentence for briefings.
func realBriefLine(b EMPositionBook, withDay bool) string {
	if len(b.Positions) == 0 {
		return fmt.Sprintf("实盘空仓；总资产 ¥%.2f，可用 ¥%.2f。", b.TotalAssets, b.Cash)
	}
	parts := make([]string, 0, len(b.Positions))
	for _, p := range b.Positions {
		parts = append(parts, fmt.Sprintf("%s %s %d股 成本%.3f 现价%.3f %+.2f%%(%+.2f元)",
			p.Code, p.Name, p.Qty, p.Cost, p.Price, p.PnLPct, p.PnL))
	}
	head := fmt.Sprintf("实盘 %d 只：%s；总资产 ¥%.2f，持仓盈亏 %+.2f元",
		len(b.Positions), strings.Join(parts, "；"), b.TotalAssets, b.TotalPnL)
	if withDay {
		head += fmt.Sprintf("，当日 %+.2f元", b.DayPnL)
	}
	return head + "。"
}

// mentionsPaper reports whether the user explicitly asks about the shadow /
// paper account rather than their real brokerage positions.
func mentionsPaper(q string) bool {
	lower := strings.ToLower(q)
	return queryHas(lower, "纸面", "影子", "模拟盘", "模拟账", "虚拟盘", "策略账", "selectstock账", "25000", "25,000")
}
