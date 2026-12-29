package main

import (
	"fmt"
	"log"
	"strings"
	"time"

	"github.com/egoist/mygo"
)

// ProactiveEvent is something the assistant noticed on its own and decided is
// worth telling the user about — no question required.
type ProactiveEvent struct {
	Key    string // dedup key
	Level  string // "info" | "warn" | "urgent"
	Title  string
	Body   string
	Advice string // read-only guidance grounded in the rules; never places orders
	Action string // "console" | "" (quick action offered in the expanded panel)
}

type proactiveState struct {
	initialized   bool
	wasOnline     bool
	lastMsgKey    string
	lastOrderKey  string
	lastLedgerKey string
	prevRisk      int
	prevPnLState  string // "loss" | "breakeven" | "profit"
	seen          map[string]time.Time
}

func newProactiveState() *proactiveState {
	return &proactiveState{seen: map[string]time.Time{}}
}

func (p *proactiveState) emitOnce(key string, window time.Duration) bool {
	last, ok := p.seen[key]
	if ok && time.Since(last) < window {
		return false
	}
	p.seen[key] = time.Now()
	// Keep the map small.
	if len(p.seen) > 80 {
		for k, t := range p.seen {
			if time.Since(t) > 2*time.Hour {
				delete(p.seen, k)
			}
		}
	}
	return true
}

func ledgerKey(rows []LedgerRow) string {
	if len(rows) == 0 {
		return ""
	}
	r := rows[0]
	return fmt.Sprintf("%s|%s|%s|%.3f|%d|%v", r.Date, r.Code, r.Action, r.Price, r.Qty, r.Voided)
}

func msgKey(rows []MessageItem) string {
	if len(rows) == 0 {
		return ""
	}
	m := rows[0]
	return m.Title + "|" + m.CreatedAt + "|" + m.EventCode
}

func orderKey(o PaperOrder) string {
	return fmt.Sprintf("%s|%s|%.3f|%d", o.Code, o.SignalDay, o.LimitPrice, o.Qty)
}

func pnlState(amt float64) string {
	if amt > 0.01 {
		return "profit"
	}
	return "loss"
}

// detect compares the new snapshot with the previous one and the authoritative
// rules to produce actionable, de-duplicated alerts. It is purely read-only.
func (p *proactiveState) detect(cur *Snapshot, rules ruleDigest) []ProactiveEvent {
	var out []ProactiveEvent
	add := func(ev ProactiveEvent) { out = append(out, ev) }

	if !p.initialized {
		// First poll establishes a baseline; never spam historical events.
		p.initialized = true
		p.wasOnline = cur.APIOnline
		p.lastMsgKey = msgKey(cur.Messages)
		p.lastOrderKey = orderKey(cur.Order)
		p.lastLedgerKey = ledgerKey(cur.Ledger)
		p.prevRisk = cur.News.Counts.Risk
		amt, _ := cur.PnL()
		p.prevPnLState = pnlState(amt)
		return out
	}

	// 1. Service availability
	if p.wasOnline && !cur.APIOnline {
		if p.emitOnce("api:offline", 10*time.Minute) {
			add(ProactiveEvent{
				Key: "api:offline", Level: "warn",
				Title:  "数据源断开了",
				Body:   "暂时读不到 8010 账户数据，我会每 30 秒自动重试。",
				Advice: "先确认 SelectStock 服务是否在运行；恢复后我会第一时间告诉你。",
				Action: "console",
			})
		}
	} else if !p.wasOnline && cur.APIOnline {
		if p.emitOnce("api:online", 10*time.Minute) {
			add(ProactiveEvent{
				Key: "api:online", Level: "info",
				Title: "数据源恢复了",
				Body:  "已重新连上 SelectStock，实时数据继续刷新～",
			})
		}
	}
	p.wasOnline = cur.APIOnline

	// 2. New in-app message
	mk := msgKey(cur.Messages)
	if mk != "" && p.lastMsgKey != "" && mk != p.lastMsgKey {
		m := cur.Messages[0]
		title := m.Title
		if title == "" {
			title = m.EventCode
		}
		if p.emitOnce("msg:"+mk, 30*time.Minute) {
			add(ProactiveEvent{
				Key: "msg:" + mk, Level: "info",
				Title:  "新提醒：" + title,
				Body:   m.Content,
				Advice: "可打开控制台查看完整提醒与处理记录。",
				Action: "console",
			})
		}
	}
	p.lastMsgKey = mk

	// 3. New order plan
	ok := orderKey(cur.Order)
	if cur.Order.Code != "" && p.lastOrderKey != "" && ok != p.lastOrderKey {
		if p.emitOnce("order:"+ok, 2*time.Hour) {
			add(ProactiveEvent{
				Key: "order:" + ok, Level: "info",
				Title:  "纸面策略 · 明日委托已生成",
				Body:   fmt.Sprintf("%s 限价 %.2f 元，计划 %d 股（约 ¥%.0f）", cur.Order.Code, cur.Order.LimitPrice, cur.Order.Qty, cur.Order.Amount),
				Advice: "最终挂单价以 range_pricing 实时估值为准，明早开盘前留意确认。",
				Action: "console",
			})
		}
	}
	p.lastOrderKey = ok

	// 4. New ledger fill (buy / sell)
	lk := ledgerKey(cur.Ledger)
	if lk != "" && p.lastLedgerKey != "" && lk != p.lastLedgerKey {
		r := cur.Ledger[0]
		if p.emitOnce("ledger:"+lk, 30*time.Minute) {
			verb := "成交"
			if strings.Contains(strings.ToLower(r.Action), "buy") || strings.Contains(r.Action, "买") {
				verb = "买入成交"
			} else if strings.Contains(strings.ToLower(r.Action), "sell") || strings.Contains(r.Action, "卖") {
				verb = "卖出成交"
			}
			add(ProactiveEvent{
				Key: "ledger:" + lk, Level: "info",
				Title:  "纸面策略 · " + verb + "：" + r.Code,
				Body:   fmt.Sprintf("%s %.2f 元 × %d 股", r.Date, r.Price, r.Qty),
				Advice: "账本已由主链路落账，小助理只做只读播报。",
				Action: "console",
			})
		}
	}
	p.lastLedgerKey = lk

	// 5. Position risk: stop-loss proximity / breach, breakeven, expiry
	h := cur.State.Holding
	if h.Qty > 0 {
		price := cur.Quote.Price
		amt, pct := cur.PnL()
		stopPct := rules.Exit.StopPct // -0.05
		if stopPct >= 0 {
			stopPct = -0.05
		}
		stopPrice := h.CostBasis * (1 + stopPct)
		if price > 0 {
			if price <= stopPrice {
				key := fmt.Sprintf("stop:hit:%s:%s", h.Code, time.Now().Format("2006-01-02"))
				if p.emitOnce(key, 30*time.Minute) {
					add(ProactiveEvent{
						Key: key, Level: "urgent",
						Title:  fmt.Sprintf("纸面策略 %s 已触及止损线", h.Code),
						Body:   fmt.Sprintf("现价 %.2f ≤ 止损价 %.2f，浮亏 %+.2f 元 (%+.2f%%)", price, stopPrice, amt, pct),
						Advice: "按现行口径止损先挂「触发现价×1.005」限价单，14:57 未触及按现价兜底，不跨日；请尽快到控制台确认。",
						Action: "console",
					})
				}
			} else if price <= stopPrice*1.02 {
				key := fmt.Sprintf("stop:near:%s:%s", h.Code, time.Now().Format("2006-01-02"))
				if p.emitOnce(key, 30*time.Minute) {
					add(ProactiveEvent{
						Key: key, Level: "warn",
						Title:  fmt.Sprintf("纸面策略 %s 接近止损线", h.Code),
						Body:   fmt.Sprintf("现价 %.2f，止损价 %.2f，仅差 %.2f 元", price, stopPrice, price-stopPrice),
						Advice: "留意盘中波动，止损口径为 -5% 挂限价单、14:57 兜底。",
						Action: "console",
					})
				}
			}
		}

		state := pnlState(amt)
		if state == "profit" && p.prevPnLState == "loss" {
			key := fmt.Sprintf("breakeven:%s:%s", h.Code, time.Now().Format("2006-01-02"))
			if p.emitOnce(key, time.Hour) {
				add(ProactiveEvent{
					Key: key, Level: "info",
					Title:  fmt.Sprintf("纸面策略 %s 浮盈转正，已到保本区间", h.Code),
					Body:   fmt.Sprintf("现价 %.2f，浮盈 %+.2f 元 (%+.2f%%)", price, amt, pct),
					Advice: "按现行口径，盘中达到保本价即可开始分批止盈，具体档位以盯盘目标价为准。",
					Action: "console",
				})
			}
		}
		p.prevPnLState = state

		// Holding duration (natural days as a conservative proxy for trading days).
		if maxDays := rules.Exit.MaxHoldTradingDays; maxDays > 0 && h.BuyDate != "" {
			if bd, err := time.ParseInLocation("2006-01-02", h.BuyDate[:10], time.Local); err == nil {
				elapsed := int(time.Since(bd).Hours() / 24)
				if elapsed >= maxDays+1 { // 10 trading days ≈ 14 natural days
					key := fmt.Sprintf("expiry:%s:%s", h.Code, time.Now().Format("2006-01-02"))
					if p.emitOnce(key, 6*time.Hour) {
						add(ProactiveEvent{
							Key: key, Level: "warn",
							Title:  fmt.Sprintf("纸面策略 %s 临近持仓到期", h.Code),
							Body:   fmt.Sprintf("买入日 %s，已过 %d 个自然日（上限 %d 个交易日）", h.BuyDate[:10], elapsed, maxDays),
							Advice: "最多持仓 10 个交易日，到期由盯盘兜底处理；可到控制台核对剩余天数。",
							Action: "console",
						})
					}
				}
			}
		}
	} else {
		p.prevPnLState = "loss"
	}

	// 6. News risk count increased
	if cur.News.Counts.Risk > p.prevRisk && p.emitOnce("news:risk:"+cur.News.Day, 3*time.Hour) {
		add(ProactiveEvent{
			Key: "news:risk:" + cur.News.Day, Level: "info",
			Title:  "消息面风险增加",
			Body:   fmt.Sprintf("%s 风险条目 %d → %d", cur.News.Day, p.prevRisk, cur.News.Counts.Risk),
			Advice: "可在控制台查看具体风险公告，结合持仓判断。",
			Action: "console",
		})
	}
	p.prevRisk = cur.News.Counts.Risk

	return out
}

// proactiveEngine connects detection with the three user-visible channels:
// bubble, desktop notification, and the chat log in the expanded panel.
type proactiveEngine struct {
	state  *proactiveState
	latest *ProactiveEvent
	avatar []byte
}

func newProactiveEngine(avatar []byte) *proactiveEngine {
	return &proactiveEngine{state: newProactiveState(), avatar: avatar}
}

func (e *proactiveEngine) handle(a *assistantApp, snap *Snapshot) {
	events := e.state.detect(snap, a.assistant.rules)
	for _, r := range a.assistant.mem.dueReminders(time.Now()) {
		events = append(events, ProactiveEvent{
			Key: "reminder:" + r.ID, Level: "info",
			Title: "你设的提醒到点了", Body: r.Text,
		})
	}
	book, hasReal := a.assistant.realBook()
	if hasReal {
		// The assistant watches the user's real brokerage account. Paper-book
		// (shadow account) events are suppressed so notifications, bubbles and
		// the chat log never mix 002414/000620 into real-account monitoring.
		kept := events[:0]
		for _, ev := range events {
			if !paperBookEvent(ev.Key) {
				kept = append(kept, ev)
			}
		}
		events = kept
	}
	if a.cfg.dailyOn() {
		devs := dailyScheduler{}.dueWithBook(time.Now(), snap, a.assistant.rules, a.assistant.mem, book)
		if a.assistant.em != nil && len(devs) > 0 {
			for i := range devs {
				for _, suffix := range []string{"|premarket", "|open", "|midday", "|tail", "|close"} {
					if strings.HasSuffix(devs[i].Key, suffix) {
						if line := a.assistant.em.tBriefLine(book); line != "" {
							devs[i].Body += line
						}
					}
				}
			}
		}
		events = append(events, devs...)
	}
	if len(events) == 0 {
		return
	}
	e.emit(a, events)
}

// paperBookEvent reports whether an event originates from the SelectStock
// paper book (shadow account) rather than the user's real brokerage account.
func paperBookEvent(key string) bool {
	for _, p := range []string{"order:", "ledger:", "stop:", "stop:near:", "breakeven:", "expiry:"} {
		if strings.HasPrefix(key, p) {
			return true
		}
	}
	return false
}

// emit delivers proactive events to bubble, chat log, voice and desktop
// notifications. It is safe to call from background monitor goroutines.
func (e *proactiveEngine) emit(a *assistantApp, events []ProactiveEvent) {
	if len(events) == 0 || a.win == nil {
		return
	}
	a.win.Update(func() {
		for _, ev := range events {
			ev := ev
			e.latest = &ev
			icon := "💬"
			if ev.Level == "warn" {
				icon = "⚠️"
			} else if ev.Level == "urgent" {
				icon = "🚨"
			}
			a.setBubble(icon + " " + ev.Title)
			line := icon + " " + ev.Title
			if ev.Body != "" {
				line += "\n" + ev.Body
			}
			if ev.Advice != "" {
				line += "\n建议：" + ev.Advice
			}
			a.chat = append(a.chat, "小助理: "+line)
			if len(a.chat) > 40 {
				a.chat = a.chat[len(a.chat)-40:]
			}
			log.Printf("proactive [%s] %s | %s", ev.Level, ev.Title, ev.Body)
			if voiceEnabled() && (ev.Level != "info" || strings.HasPrefix(ev.Key, "reminder:") || strings.HasPrefix(ev.Key, "daily:")) {
				speakText(ev.Title + "。" + ev.Body)
			}
			if a.cfg.notificationsOn() && mygo.NotificationsSupported() {
				n := mygo.NewNotification(mygo.NotificationOptions{
					Title:    "SelectStock 小助理 · " + ev.Title,
					Subtitle: ev.Body,
					Body:     ev.Advice,
					Group:    "SelectStock",
					Image:    e.avatar,
				})
				if err := n.Show(); err != nil {
					log.Printf("notification failed: %v", err)
				}
			}
		}
	})
}

func (e *proactiveEngine) openConsole(a *assistantApp) {
	_ = mygo.Shell.OpenExternal(a.cfg.consoleURL())
}
