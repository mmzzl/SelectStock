package main

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

const rulesPath = "/data/work/SelectStock/config/paper_book_rules.json"

type ruleDigest struct {
	Version  string `json:"version"`
	Revision string `json:"revision"`
	Status   string `json:"status"`
	Account  struct {
		Capital      float64 `json:"capital"`
		MaxPositions int     `json:"max_positions"`
		Note         string  `json:"note"`
	} `json:"account"`
	Exit struct {
		StopPct            float64 `json:"stop_pct"`
		MaxHoldTradingDays int     `json:"max_hold_trading_days"`
	} `json:"exit"`
	Cost struct {
		CommissionPct  float64 `json:"commission_pct"`
		StampTaxPct    float64 `json:"stamp_tax_pct"`
		TransferFeePct float64 `json:"transfer_fee_pct"`
		SellTotalPct   float64 `json:"sell_total_pct"`
	} `json:"cost"`
}

// builtinRuleDigest mirrors paper_book_rules.json (ACTIVE 2026-11-12 /
// revision 2026-12-16-rangepricing) for Windows/remote clients that have no
// local copy of the host's rules file. It is read-only reference data only.
func builtinRuleDigest() ruleDigest {
	r := ruleDigest{
		Version:  "2026-11-12",
		Revision: "2026-12-16-rangepricing",
		Status:   "ACTIVE",
	}
	r.Account.Capital = 25000
	r.Account.MaxPositions = 1
	r.Exit.StopPct = -0.05
	r.Exit.MaxHoldTradingDays = 10
	r.Cost.SellTotalPct = 0.001
	return r
}

func loadRuleDigest() ruleDigest {
	r := builtinRuleDigest()
	// Candidate paths: explicit env, next to the executable, then Linux host.
	paths := []string{}
	if v := os.Getenv("SELECTSTOCK_RULES_PATH"); v != "" {
		paths = append(paths, v)
	}
	if exe, err := os.Executable(); err == nil {
		paths = append(paths, filepath.Join(filepath.Dir(exe), "paper_book_rules.json"))
	}
	paths = append(paths, rulesPath)
	for _, p := range paths {
		if b, err := os.ReadFile(p); err == nil {
			var loaded ruleDigest
			if json.Unmarshal(b, &loaded) == nil && loaded.Version != "" {
				return loaded
			}
		}
	}
	return r
}

var codePattern = regexp.MustCompile(`\b(\d{6})\b`)

// Assistant is a friendly, read-only personal assistant grounded in the
// live SelectStock snapshot, authoritative paper-book rules, long-term memory,
// and an optional local LLM brain with a whitelisted tool protocol.
type Assistant struct {
	rules      ruleDigest
	mem        *Memory
	brain      *Brain
	client     *apiClient
	mcp        *mcpManager
	em         *emTracker
	consoleURL string
}

func newAssistant(cfg Config) *Assistant {
	if cfg.APIBase == "" {
		cfg.APIBase = apiBaseDefault
	}
	rules := loadRuleDigest()
	mem := loadMemory()
	a := &Assistant{rules: rules, mem: mem, brain: newBrain(mem, rules, cfg), client: newAPIClient(cfg), consoleURL: cfg.consoleURL()}
	a.brain.advice = func(s *Snapshot, code string) string { return a.BuildAdvice(s, code) }
	// External MCP tools (e.g. browser-mcp): start lazily in the background so
	// window creation is never blocked by a slow server.
	a.mcp = newMCPManager(cfg.MCPServers)
	a.brain.mcp = a.mcp
	a.em = newEMTracker(cfg, a.mcp)
	a.em.client = a.client
	a.brain.em = func(refresh bool) string {
		if a.em == nil || !a.em.configured() {
			return "未接入东方财富客户端工具（em MCP）"
		}
		if refresh {
			if _, _, err := a.em.Refresh(); err != nil {
				return "刷新东方财富持仓失败：" + err.Error()
			}
		}
		b := a.em.Current()
		if b.UpdatedAt.IsZero() {
			return "还没有东方财富持仓数据"
		}
		return b.Summary() + "\n" + a.em.FormatMonitorStatus()
	}
	a.brain.emContext = a.emContext
	if a.mcp.hasServers() {
		go a.mcp.refresh()
	}
	return a
}

// Close releases external tool processes (called when the assistant exits).
func (a *Assistant) Close() {
	if a.mcp != nil {
		a.mcp.Close()
	}
}

// ReplyWithAction tries the LLM brain first (with tool calls), then falls back
// to deterministic local rules. It never touches the paper-trading book.
func (a *Assistant) ReplyWithAction(q string, s *Snapshot) (string, *ProposedAction) {
	q = strings.TrimSpace(q)
	if q == "" {
		return "嗯？我在这儿呢，想问点什么呀～", nil
	}
	// Professional analysis questions are answered deterministically from live
	// data (technical stats + rules + risk/reward): faster and never invented.
	if isAdviceQuery(q) {
		code := ""
		if m := codePattern.FindString(q); m != "" {
			code = m
		}
		ans := a.BuildAdvice(s, code)
		a.mem.remember(q, ans)
		return ans, nil
	}
	// Explicit "open/screenshot this URL" requests go straight to browser-mcp
	// so they work deterministically even when the LLM is slow or offline.
	if ans, ok := a.tryBrowserCommand(q); ok {
		a.mem.remember(q, ans)
		return ans, nil
	}
	// "更新持仓" / "东方财富实盘持仓" / "持仓监控" go straight to the
	// EastMoney tracker (deterministic, no LLM round trip).
	if ans, ok := a.tryTCommand(q); ok {
		a.mem.remember(q, ans)
		return ans, nil
	}
	if ans, ok := a.tryEMCommand(q); ok {
		a.mem.remember(q, ans)
		return ans, nil
	}
	if ans, act := a.brain.Reply(q, s); ans != "" {
		a.mem.remember(q, ans)
		return ans, act
	}
	ans := a.localReply(q, s)
	a.mem.remember(q, ans)
	return ans, nil
}

func (a *Assistant) Reply(q string, s *Snapshot) string {
	ans, _ := a.ReplyWithAction(q, s)
	return ans
}

func (a *Assistant) localReply(q string, s *Snapshot) string {
	t := strings.ToLower(q)
	has := func(words ...string) bool {
		for _, w := range words {
			if strings.Contains(t, strings.ToLower(w)) {
				return true
			}
		}
		return false
	}

	// 1. Greeting / capability
	if has("你好", "hi", "hello", "在吗", "早", "晚上好") {
		return "在的在的～我是 SelectStock 的小助理。你的东方财富实盘持仓和盈亏我会一直盯着（异动、接近/回到回本价都会提醒）；SelectStock 纸面策略账本也会同步播报，但会标成「纸面策略」。想问什么直接说就行。"
	}

	// 1.5 Professional analysis (technical + rule constraints + risk/reward).
	if isAdviceQuery(q) {
		code := ""
		if m := codePattern.FindString(q); m != "" {
			code = m
		}
		return a.BuildAdvice(s, code)
	}
	if has("能做什么", "帮助", "help", "怎么用", "功能") {
		return "我可以帮你查：① 东方财富实盘持仓与实时浮盈（默认，说「更新持仓」会去客户端重新读一次持仓页）② 实盘异动/回本价提醒 ③ 实盘做T：高抛低吸降成本（说「做T计划」看今日高抛/回补价，成交后回我一句登记台账）④ 专业分析（技术面+回本价距离）⑤ 纸面策略账本（要明确说「纸面」才看）⑥ 消息面与站内信 ⑦ 规则与系统状态 ⑧ 打开网页/截图；试试「做T计划」或者「现在赚了多少」～"
	}
	if has("时间", "几点", "日期", "今天几号") {
		return "现在是 " + time.Now().Format("2006-01-02 15:04:05") + "，盘中我每 30 秒会刷一次数据哦。"
	}

	// 2. Account / PnL / position: the real brokerage account is primary; the
	// paper book only answers when 纸面/影子 is mentioned or no real data exists.
	if has("持仓", "买了什么", "手里", "账户", "权益", "总资产", "多少钱", "现金", "仓位") ||
		(has("赚", "亏", "盈", "浮盈", "收益", "赔") && !has("规则", "怎么")) {
		if !mentionsPaper(q) {
			if _, ok := a.realBook(); ok {
				lines := a.realOverviewLines()
				reply := strings.Join(lines[:min(len(lines), 8)], "\n")
				if pl := a.paperLine(s); pl != "" {
					reply += "\n" + pl + "（仅策略跟踪，不是你的真实持仓）"
				}
				return reply
			}
		}
		if !s.APIOnline {
			return "8010 接口暂时连不上，我现在拿不到账本数据…等它恢复我再告诉你。"
		}
		lines := s.SummaryLines()
		return "看了一眼纸面策略账本～\n" + strings.Join(lines[:min(len(lines), 3)], "\n")
	}

	// 3. Tomorrow's order / buy plan
	if has("明天", "明日", "委托", "买单", "低吸", "挂单价", "买什么", "下一交易日") {
		if s.Order.Code == "" {
			return "明天暂时没有生成委托单，等 17:50 的调度跑完我再看看～"
		}
		return fmt.Sprintf("明日委托：%s，限价 %.2f 元，计划 %d 股（约 ¥%.0f），信号日 %s 收盘 %.2f 元。\n口径是信号日收盘×(1-2%%) 的保守低吸，最终挂单以 range_pricing 实时估值为准。",
			s.Order.Code, s.Order.LimitPrice, s.Order.Qty, s.Order.Amount,
			s.Order.SignalDay, s.Order.PriceBaseClose)
	}

	// 4. Watch target / watchlist
	if has("盯价", "目标", "观察池", "watch", "看池") {
		if s.Target.Code == "" {
			return "今天没有盯价目标，可能已经处理完或空仓中～"
		}
		var b strings.Builder
		fmt.Fprintf(&b, "盯价目标 %s：昨收 %.2f，低吸参考 %.2f，计划 %d 股。",
			s.Target.Code, s.Target.PriceBaseClose, s.Target.LimitPrice, s.Target.QtyHint)
		if len(s.Target.WatchList) > 0 {
			b.WriteString("\n观察池前几名：")
			for i, w := range s.Target.WatchList {
				if i >= 4 {
					break
				}
				fmt.Fprintf(&b, "\n%d. %s  %.2f（挂 %.2f）", w.Rank, w.Code, w.SignalClose, w.LimitPrice)
			}
		}
		return b.String()
	}

	// 5. Ledger / trades
	if has("流水", "成交", "交易记录", "历史", "最近买卖", "账本") {
		if len(s.Ledger) == 0 {
			return "最近没有读到成交流水～"
		}
		var b strings.Builder
		b.WriteString("最近几笔流水：")
		for i, r := range s.Ledger {
			if i >= 4 {
				break
			}
			fmt.Fprintf(&b, "\n%s %s %s %.2f×%d", r.Date, r.Code, r.Action, r.Price, r.Qty)
		}
		return b.String()
	}

	// 6. News (check before 站内信: "消息面" contains "消息")
	if has("新闻", "消息面", "利好", "利空", "风险", "公告") {
		c := s.News.Counts
		if s.News.Day == "" {
			return "今天还没读到消息面汇总，稍后再问我吧～"
		}
		stale := ""
		if s.News.Stale > 0 {
			stale = fmt.Sprintf("（滞后 %d 天）", s.News.Stale)
		}
		return fmt.Sprintf("%s 消息面%s：利好 %d、利空 %d、风险 %d、关注 %d 条。要细看哪一类可以打开控制台～",
			s.News.Day, stale, c.Bullish, c.Bearish, c.Risk, c.Watch)
	}

	// 7. Messages / notifications
	if has("消息", "通知", "提醒", "未读", "站内信") {
		if len(s.Messages) == 0 {
			return "站内信是空的，暂时没有新提醒～"
		}
		var b strings.Builder
		b.WriteString("最新站内信：")
		for i, m := range s.Messages {
			if i >= 3 {
				break
			}
			status := "未读"
			if m.ReadStatus {
				status = "已读"
			}
			fmt.Fprintf(&b, "\n[%s] %s：%s", status, m.Title, m.Content)
		}
		return b.String()
	}

	// 8. Rules (authoritative JSON)
	if has("规则", "口径", "止损", "止盈", "几天", "本金", "最大持仓", "t+1", "t＋1") {
		r := a.rules
		return fmt.Sprintf("现行真源 paper_book_rules.json（version %s / %s）：\n本金 ¥%.0f，单票串行最多同时持 %d 只（清仓当日可按观察池接续买 1 只）；止损 %.0f%%；盘中到保本价可分批止盈；最多持仓 %d 个交易日；A 股 T+1 买入当日不可卖。",
			r.Version, r.Revision, r.Account.Capital, r.Account.MaxPositions,
			r.Exit.StopPct*100, r.Exit.MaxHoldTradingDays)
	}

	// 9. System status
	if has("系统", "服务", "状态", "cpu", "内存", "磁盘", "健康", "8010", "api") {
		if !s.APIOnline {
			return "8010 目前连不上，我暂时只好看家了…"
		}
		m, _ := json.Marshal(s.Metrics)
		return "8010 API 在线，数据每 30 秒刷新一次。系统指标：" + string(m)
	}

	// 10. Specific 6-digit code (real holdings first)
	if m := codePattern.FindStringSubmatch(q); len(m) > 1 {
		code := m[1]
		if book, ok := a.realBook(); ok {
			for _, p := range book.Positions {
				if p.Code == code {
					return fmt.Sprintf("%s %s 实盘 %d 股，成本 %.3f，现价 %.3f，浮动 %+.2f 元 (%+.2f%%)。",
						p.Code, p.Name, p.Qty, p.Cost, p.Price, p.PnL, p.PnLPct)
				}
			}
		}
		if s.HasQuote && s.Quote.Code == code {
			return fmt.Sprintf("%s 现价 %.2f，涨跌幅 %+.2f%%，今日 %.2f~%.2f。",
				code, s.Quote.Price, s.Quote.ChangePct, s.Quote.Low, s.Quote.High)
		}
		for _, w := range s.Target.WatchList {
			if w.Code == code {
				return fmt.Sprintf("%s 在观察池第 %d 名，信号日收盘 %.2f，低吸参考 %.2f。",
					code, w.Rank, w.SignalClose, w.LimitPrice)
			}
		}
		return "我这边看到的代码是 " + code + "，但它不在当前持仓或观察池里～可以让我查大盘或账本。"
	}

	return "嗯…这个问题我暂时没把握，不想乱编数据误导你。可以问我持仓、盈亏、明日委托、盯价、流水、消息、规则或服务状态，我都很擅长～"
}

var urlPattern = regexp.MustCompile(`https?://[^\s，。；、）)"'<>]+`)

// domainPattern matches bare host names like "example.com" or "www.luro.uno/x"
// (restricted to common web TLDs so file names such as rules.json never match).
var domainPattern = regexp.MustCompile(`(?i)\b((?:[a-z0-9-]+\.)+(?:com|cn|net|org|io|dev|app|uno|top|xyz|info|me|co|gov|edu|cc|tv|ai|tech|site|online|shop|cloud|link|vip|pro|hk|tw)(?:/[^\s，。；、）)"'<>]*)?)\b`)

func queryHas(q string, words ...string) bool {
	for _, w := range words {
		if strings.Contains(q, w) {
			return true
		}
	}
	return false
}

// tryBrowserCommand handles explicit URL commands via the browser MCP server.
func (a *Assistant) tryBrowserCommand(q string) (string, bool) {
	if a.mcp == nil || !a.mcp.hasServer("browser") {
		return "", false
	}
	lower := strings.ToLower(q)
	wantShot := queryHas(lower, "截图", "截个图", "截屏", "拍个", "拍一张")
	browseWords := queryHas(lower, "打开", "访问", "看看", "浏览", "看一下", "上一下", "进入", "标题", "浏览器", "网页", "网站", "页面")
	url := ""
	if m := urlPattern.FindString(q); m != "" && (wantShot || browseWords) {
		url = strings.TrimRight(m, ".")
	}
	if url == "" && browseWords && !queryHas(lower, "控制台", "持仓", "账本", "委托") {
		if m := domainPattern.FindStringSubmatch(q); len(m) > 1 {
			url = "https://" + strings.TrimRight(m[1], ".")
		}
	}
	if url == "" && strings.Contains(q, "控制台") && (wantShot || queryHas(lower, "打开", "看看", "访问")) {
		url = a.consoleURL
	}
	if url == "" {
		return "", false
	}
	wantBrowse := wantShot || browseWords
	if !wantBrowse {
		return "", false
	}
	nav, err := a.mcp.Call("mcp_browser_navigate", map[string]any{"url": url})
	if err != nil {
		return "浏览器没能打开这个网址…" + err.Error(), true
	}
	title := pageTitle(nav)
	headline := "已经用浏览器打开 " + url
	if title != "" {
		headline += "，页面标题是「" + title + "」"
	}
	if !wantShot {
		return headline + "～", true
	}
	path := filepath.Join(shotsDir(), "shot-"+time.Now().Format("20060102-150405")+".png")
	if _, err := a.mcp.Call("mcp_browser_screenshot", map[string]any{"save_path": path, "full_page": true}); err != nil {
		return headline + "，但截图失败了：" + err.Error(), true
	}
	return headline + "，整页截图已保存到 " + path + "～", true
}

// pageTitle extracts the title from browser_navigate's structured JSON result
// ({"title":"...","url":"..."}), falling back to the raw text.
func pageTitle(result string) string {
	start := strings.Index(result, "{")
	end := strings.LastIndex(result, "}")
	if start >= 0 && end > start {
		var v struct {
			Title string `json:"title"`
		}
		if json.Unmarshal([]byte(result[start:end+1]), &v) == nil && v.Title != "" {
			return v.Title
		}
	}
	return ""
}

func min(a, b int) int {
	if a < b {
		return a
	}
	return b
}
