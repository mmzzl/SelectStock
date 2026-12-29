package main

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

const defaultPersona = "你是 SelectStock 的桌面小助理，一位 MyGO!!!!! 气质的看板娘：语气温柔、简洁、略带一点害羞，称呼对方「你」，偶尔用「～」收尾。" +
	"你只依据下面给出的实时数据与真源规则回答，绝不编造数字、绝不给出具体买卖指令、绝不声称自己改了账本。" +
	"如果数据不足就直说「我这边看不到」，不要猜。回答控制在 2~4 句，像聊天而不是写报告。"

type ChatTurn struct {
	At   string `json:"at"`
	Role string `json:"role"`
	Text string `json:"text"`
}

type LocalReminder struct {
	ID        string `json:"id"`
	Text      string `json:"text"`
	DueAt     string `json:"due_at,omitempty"`
	CreatedAt string `json:"created_at"`
	Done      bool   `json:"done"`
}

const (
	maxMemoryFacts   = 200
	maxMemoryHistory = 200 // recent turns kept hot; older turns are archived
	dailyDoneKeepDays = 14
)

// Memory is persisted per-user; it never touches the paper-trading book.
type Memory struct {
	mu        sync.Mutex      `json:"-"`
	Persona   string          `json:"persona"`
	Facts     []string        `json:"facts"`
	History   []ChatTurn      `json:"history"`
	Reminders []LocalReminder `json:"reminders"`
	DailyDone []string        `json:"daily_done,omitempty"` // "YYYY-MM-DD|task" dedup for daily routine
	UpdatedAt string          `json:"updated_at"`
}

func memoryPath() string {
	return filepath.Join(filepath.Dir(configPath()), "memory.json")
}

func loadMemory() *Memory {
	m := &Memory{Persona: defaultPersona}
	if b, err := os.ReadFile(memoryPath()); err == nil {
		var loaded Memory
		if json.Unmarshal(b, &loaded) == nil {
			if loaded.Persona != "" {
				m.Persona = loaded.Persona
			}
			m.Facts = loaded.Facts
			m.History = loaded.History
			m.Reminders = loaded.Reminders
			m.DailyDone = loaded.DailyDone
		}
	}
	return m
}

func (m *Memory) save() {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.saveLocked()
}

// saveLocked writes atomically (temp file + rename) so a crash or restart
// mid-write can never truncate or corrupt long-term memory.
func (m *Memory) saveLocked() {
	m.UpdatedAt = time.Now().Format(time.RFC3339)
	b, _ := json.MarshalIndent(m, "", "  ")
	p := memoryPath()
	tmp := p + ".tmp"
	if os.WriteFile(tmp, b, 0600) != nil {
		return
	}
	_ = os.Rename(tmp, p)
}

// archiveTurns appends evicted turns to archive/YYYY-MM.jsonl so conversation
// history is retained long-term even after it leaves the hot window.
func archiveTurns(turns []ChatTurn) {
	if len(turns) == 0 {
		return
	}
	dir := filepath.Join(filepath.Dir(memoryPath()), "archive")
	_ = os.MkdirAll(dir, 0700)
	month := time.Now().Format("2006-01")
	f, err := os.OpenFile(filepath.Join(dir, month+".jsonl"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil {
		return
	}
	defer f.Close()
	for _, t := range turns {
		if b, err := json.Marshal(t); err == nil {
			_, _ = f.Write(append(b, '\n'))
		}
	}
}

func (m *Memory) hasDailyDone(key string) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	for _, k := range m.DailyDone {
		if k == key {
			return true
		}
	}
	return false
}

func (m *Memory) markDailyDone(key string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	for _, k := range m.DailyDone {
		if k == key {
			return
		}
	}
	m.DailyDone = append(m.DailyDone, key)
	// Keep only recent days so the file stays compact.
	cutoff := time.Now().AddDate(0, 0, -dailyDoneKeepDays).Format("2006-01-02")
	kept := m.DailyDone[:0]
	for _, k := range m.DailyDone {
		if len(k) >= 10 && k[:10] >= cutoff {
			kept = append(kept, k)
		}
	}
	m.DailyDone = kept
	m.saveLocked()
}

// recentTurns returns the last n turns for restoring the chat window on start.
func (m *Memory) recentTurns(n int) []ChatTurn {
	m.mu.Lock()
	defer m.mu.Unlock()
	if n <= 0 || len(m.History) == 0 {
		return nil
	}
	start := len(m.History) - n
	if start < 0 {
		start = 0
	}
	out := make([]ChatTurn, len(m.History)-start)
	copy(out, m.History[start:])
	return out
}

// mood describes the assistant's current emotional tone from live account state.
func (m *Memory) mood(s *Snapshot, rules ruleDigest) string {
	if !s.APIOnline {
		return "有点担心：数据源暂时连不上，语气要稳住并主动说明在重试。"
	}
	h := s.State.Holding
	if h.Qty <= 0 {
		return "平静待命：当前空仓，可以轻快些，留意明日委托。"
	}
	amt, pct := s.PnL()
	stopPct := rules.Exit.StopPct
	if stopPct >= 0 {
		stopPct = -0.05
	}
	stopPrice := h.CostBasis * (1 + stopPct)
	if s.HasQuote && s.Quote.Price <= stopPrice*1.02 {
		return "紧张：现价逼近或触及止损线，语气要认真、简洁，提醒按真源口径处理。"
	}
	if amt > 0 {
		return fmt.Sprintf("开心：持仓浮盈 %+.2f 元（%+.2f%%），语气可以轻快温柔，但不鼓动加仓。", amt, pct)
	}
	return "平和：持仓小幅浮亏，客观说明即可，不渲染情绪。"
}

// extractFacts stores durable user preferences only when explicitly signalled.
var factSignals = []string{"记住", "记一下", "记下来", "以后", "我偏好", "我喜欢", "我不喜欢", "别再", "提醒我"}

func (m *Memory) extractFacts(q string) {
	t := strings.TrimSpace(q)
	if t == "" || len(t) > 120 {
		return
	}
	hit := false
	for _, sig := range factSignals {
		if strings.Contains(t, sig) {
			hit = true
			break
		}
	}
	if !hit {
		return
	}
	for _, f := range m.Facts {
		if f == t {
			return
		}
	}
	m.Facts = append(m.Facts, t)
	if len(m.Facts) > maxMemoryFacts {
		m.Facts = m.Facts[len(m.Facts)-maxMemoryFacts:]
	}
}

func (m *Memory) remember(q, ans string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	now := time.Now().Format(time.RFC3339)
	m.History = append(m.History,
		ChatTurn{At: now, Role: "user", Text: q},
		ChatTurn{At: now, Role: "assistant", Text: ans},
	)
	if len(m.History) > maxMemoryHistory {
		archiveTurns(m.History[:len(m.History)-maxMemoryHistory])
		m.History = m.History[len(m.History)-maxMemoryHistory:]
	}
	m.extractFacts(q)
	m.saveLocked()
}

func (m *Memory) addReminder(text string, dueAt string) LocalReminder {
	m.mu.Lock()
	defer m.mu.Unlock()
	r := LocalReminder{
		ID:        fmt.Sprintf("r%d", time.Now().UnixNano()),
		Text:      text,
		DueAt:     dueAt,
		CreatedAt: time.Now().Format(time.RFC3339),
	}
	m.Reminders = append(m.Reminders, r)
	if len(m.Reminders) > 30 {
		m.Reminders = m.Reminders[len(m.Reminders)-30:]
	}
	m.saveLocked()
	return r
}

// dueReminders returns reminders whose DueAt has passed and marks them done.
func (m *Memory) dueReminders(now time.Time) []LocalReminder {
	m.mu.Lock()
	defer m.mu.Unlock()
	var due []LocalReminder
	changed := false
	for i := range m.Reminders {
		r := &m.Reminders[i]
		if r.Done || r.DueAt == "" {
			continue
		}
		t, err := time.Parse(time.RFC3339, r.DueAt)
		if err == nil && !now.Before(t) {
			r.Done = true
			due = append(due, *r)
			changed = true
		}
	}
	if changed {
		m.saveLocked()
	}
	return due
}

// systemPrompt grounds the model in real-time data, authoritative rules,
// durable memory, persona/mood, and the whitelisted tool protocol.
func (m *Memory) systemPrompt(s *Snapshot, rules ruleDigest) string {
	return m.systemPromptWith(s, rules, "")
}

// systemPromptWith additionally injects extra tool docs (e.g. external MCP
// tools) right before the output-format block, where models attend best.
func (m *Memory) systemPromptWith(s *Snapshot, rules ruleDigest, extraTools string) string {
	m.mu.Lock()
	defer m.mu.Unlock()
	var b strings.Builder
	b.WriteString(m.Persona)
	b.WriteString("\n\n【当前情绪】")
	b.WriteString(m.mood(s, rules))
	b.WriteString("\n\n【真源规则 paper_book_rules.json】")
	fmt.Fprintf(&b, "version %s / revision %s；本金 ¥%.0f；单票串行最多同时持 %d 只（清仓当日可接续买 1 只）；止损 %.0f%%（先挂触发现价×1.005限价单，14:57 兜底）；盘中到保本价可分批止盈；最多持仓 %d 个交易日；A 股 T+1。",
		rules.Version, rules.Revision, rules.Account.Capital, rules.Account.MaxPositions,
		rules.Exit.StopPct*100, rules.Exit.MaxHoldTradingDays)
	b.WriteString("\n\n【纸面策略账本实时快照（SelectStock 模拟盘 ¥25000 影子账号，不是用户的真实券商持仓；仅作策略参考，只可读，勿编造）】\n")
	b.WriteString(strings.Join(s.SummaryLines(), "\n"))
	b.WriteString("\n注意：用户问「我的持仓 / 账户 / 赚了多少 / 浮盈」默认指东方财富实盘，请看上方【东方财富实盘持仓】段或用 get_em_positions；只有用户明确说「纸面 / 模拟 / 影子」时才引用本段纸面数据。")
	if s.HasQuote {
		fmt.Fprintf(&b, "\n行情时间 %s，最高 %.2f，最低 %.2f，涨跌 %+.2f%%", s.Quote.Time, s.Quote.High, s.Quote.Low, s.Quote.ChangePct)
	}
	if len(m.Facts) > 0 {
		b.WriteString("\n\n【用户偏好 / 长期记忆】\n- ")
		b.WriteString(strings.Join(m.Facts, "\n- "))
	}
	if len(m.History) > 0 {
		b.WriteString("\n\n【最近对话】\n")
		start := len(m.History) - 8
		if start < 0 {
			start = 0
		}
		for _, h := range m.History[start:] {
			fmt.Fprintf(&b, "%s: %s\n", h.Role, h.Text)
		}
	}
	b.WriteString(`
【可用工具（白名单，均为只读或本地 UI 动作；严禁任何下单、改账本、转账类操作）】
- get_state / get_order / get_target / get_ledger / get_messages / get_news / get_metrics / get_quote：纸面策略账本与行情明细（get_state 返回的是纸面账本，不是实盘）
- get_em_positions：读取东方财富实盘持仓缓存（用户的高频问题「持仓/账户/赚了多少」用它，不要用 get_state 代替）
- analyze_holding：用户问专业建议/分析/诊断/怎么看/该不该/走势时调用，参数 {"code":"可选6位代码"}，返回技术面+规则约束+风险收益的分析结果；必须基于它回答，不要自己编造均线或支撑压力数字
- open_console：用户明确想打开控制台时调用（仅提议，界面会请用户确认）
- set_reminder：用户要求定时/稍后提醒时调用，参数 {"text":"...","due_at":"RFC3339时间"}
- speak：用户要求念出来时调用，参数 {"text":"要播报的中文"}

` + extraTools + `
【输出格式】只输出一个 JSON 对象，不要 markdown、不要多余文字：
需要工具时：{"tool":"工具名","args":{...},"reply":"给用户的一句简短说明"}
直接回答时：{"tool":"","reply":"回答内容"}
严禁在 reply 中给出「买/卖某股、挂某价」这类具体交易指令，只能复述真源口径与实时数据。`)
	return b.String()
}
