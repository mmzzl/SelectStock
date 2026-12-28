package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// ProposedAction is a UI-side action the model suggested. The assistant never
// performs external/system actions implicitly; the user confirms first.
type ProposedAction struct {
	Type  string // "open_console"
	Label string
}

// Brain talks to an OpenAI-compatible local/remote LLM and executes only the
// whitelisted, read-only tool protocol defined in Memory.systemPrompt.
type Brain struct {
	URL       string
	Model     string
	APIKey    string
	Client    *http.Client
	mem       *Memory
	rules     ruleDigest
	mcp       *mcpManager                    // external stdio MCP tools (whitelisted)
	advice    func(*Snapshot, string) string // deterministic analysis tool (read-only)
	em        func(refresh bool) string      // EastMoney real positions (cached / refresh)
	emContext func() string                  // extra system-prompt section for EastMoney
}

func newBrain(mem *Memory, rules ruleDigest, cfg Config) *Brain {
	url := strings.TrimSpace(cfg.LLMURL)
	if url == "" {
		url = strings.TrimSpace(os.Getenv("SELECTSTOCK_LLM_URL"))
	}
	model := strings.TrimSpace(cfg.LLMModel)
	if model == "" {
		model = strings.TrimSpace(os.Getenv("SELECTSTOCK_LLM_MODEL"))
	}
	if model == "" {
		model = "qwen2.5-7b"
	}
	key := strings.TrimSpace(cfg.LLMAPIKey)
	if key == "" {
		key = strings.TrimSpace(os.Getenv("SELECTSTOCK_LLM_API_KEY"))
	}
	if key == "" {
		key = strings.TrimSpace(os.Getenv("OPENAI_API_KEY"))
	}
	return &Brain{
		URL:    url,
		Model:  model,
		APIKey: key,
		Client: &http.Client{Timeout: 90 * time.Second},
		mem:    mem,
		rules:  rules,
	}
}

func (b *Brain) enabled() bool {
	return b.URL != ""
}

type llmChoice struct {
	Message struct {
		Content string `json:"content"`
	} `json:"message"`
}

type llmResponse struct {
	Choices []llmChoice `json:"choices"`
}

func (b *Brain) chat(system, user string) (string, error) {
	body := map[string]any{
		"model": b.Model,
		"messages": []map[string]string{
			{"role": "system", "content": system},
			{"role": "user", "content": user},
		},
		"temperature": 0.3,
		"max_tokens":  320,
	}
	raw, _ := json.Marshal(body)
	req, err := http.NewRequest(http.MethodPost, b.URL, bytes.NewReader(raw))
	if err != nil {
		return "", err
	}
	req.Header.Set("Content-Type", "application/json")
	if b.APIKey != "" {
		req.Header.Set("Authorization", "Bearer "+b.APIKey)
	}
	resp, err := b.Client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		msg, _ := io.ReadAll(resp.Body)
		return "", fmt.Errorf("LLM HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(msg))[:160])
	}
	var out llmResponse
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return "", err
	}
	if len(out.Choices) == 0 {
		return "", fmt.Errorf("LLM empty choices")
	}
	return strings.TrimSpace(out.Choices[0].Message.Content), nil
}

var jsonFence = regexp.MustCompile("(?s)```(?:json)?\\s*(.*?)\\s*```")

type brainDecision struct {
	Tool  string         `json:"tool"`
	Args  map[string]any `json:"args"`
	Reply string         `json:"reply"`
}

func parseDecision(raw string) (brainDecision, error) {
	var d brainDecision
	s := strings.TrimSpace(raw)
	if m := jsonFence.FindStringSubmatch(s); len(m) > 1 {
		s = strings.TrimSpace(m[1])
	}
	if i := strings.Index(s, "{"); i > 0 {
		s = s[i:]
	}
	if err := json.Unmarshal([]byte(s), &d); err != nil {
		return d, err
	}
	return d, nil
}

var allowedTools = map[string]bool{
	"":                     true,
	"get_state":            true,
	"get_order":            true,
	"get_target":           true,
	"get_ledger":           true,
	"get_messages":         true,
	"get_news":             true,
	"get_metrics":          true,
	"get_quote":            true,
	"open_console":         true,
	"set_reminder":         true,
	"speak":                true,
	"analyze_holding":      true,
	"get_em_positions":     true,
	"refresh_em_positions": true,
}

// Reply runs up to two LLM turns: decide (optionally call a whitelisted tool),
// then answer grounded in the tool result. Returns ("", nil) on failure so the
// caller can fall back to deterministic local rules.
func (b *Brain) Reply(q string, s *Snapshot) (string, *ProposedAction) {
	if !b.enabled() {
		return "", nil
	}
	extra := b.mcp.PromptSection()
	if b.emContext != nil {
		extra += b.emContext()
	}
	system := b.mem.systemPromptWith(s, b.rules, extra)
	first, err := b.chat(system, "用户说："+q)
	if err != nil {
		return "", nil
	}
	d, err := parseDecision(first)
	if err == nil && strings.HasPrefix(d.Tool, "mcp_") && !b.mcp.allowed(d.Tool) {
		// Server may have finished starting after the prompt was built.
		b.mcp.refresh()
	}
	if err != nil || (!allowedTools[d.Tool] && !b.mcp.allowed(d.Tool)) {
		// If the model ignored JSON but gave a short plain answer, use it only
		// when it doesn't look like a tool call.
		if err != nil && !strings.Contains(first, `"tool"`) && len(first) > 0 && len(first) < 400 {
			return sanitizeReply(first), nil
		}
		return "", nil
	}
	if d.Tool == "" {
		if d.Reply == "" {
			return "", nil
		}
		return sanitizeReply(d.Reply), nil
	}

	toolResult, action := b.runTool(d.Tool, d.Args, s, q)
	if action != nil {
		return sanitizeReply(d.Reply), action
	}
	second, err := b.chat(system, fmt.Sprintf("用户原问题：%s\n工具 %s 的结果：%s\n请基于以上结果直接回答，只输出 {\"tool\":\"\",\"reply\":\"...\"}。", q, d.Tool, toolResult))
	if err != nil {
		if d.Reply != "" {
			return sanitizeReply(d.Reply), nil
		}
		return "", nil
	}
	d2, err := parseDecision(second)
	if err != nil || d2.Reply == "" {
		if d.Reply != "" {
			return sanitizeReply(d.Reply), nil
		}
		return "", nil
	}
	return sanitizeReply(d2.Reply), nil
}

// sanitizeReply is a last line of defense against fabricated trade instructions.
func sanitizeReply(s string) string {
	s = strings.TrimSpace(s)
	s = strings.Trim(s, "\"")
	return s
}

func strArg(args map[string]any, key string) string {
	v, _ := args[key].(string)
	return strings.TrimSpace(v)
}

func (b *Brain) runTool(name string, args map[string]any, s *Snapshot, q string) (string, *ProposedAction) {
	switch name {
	case "get_state":
		return strings.Join(s.SummaryLines(), "\n"), nil
	case "get_order":
		if s.Order.Code == "" {
			return "明日暂无委托单", nil
		}
		return fmt.Sprintf("明日委托 %s 限价 %.2f 元 %d 股 预估 ¥%.0f 信号日 %s 收盘 %.2f",
			s.Order.Code, s.Order.LimitPrice, s.Order.Qty, s.Order.Amount, s.Order.SignalDay, s.Order.PriceBaseClose), nil
	case "get_target":
		if s.Target.Code == "" {
			return "今日无盯价目标", nil
		}
		var sb strings.Builder
		fmt.Fprintf(&sb, "盯价目标 %s 昨收 %.2f 低吸 %.2f 计划 %d 股；观察池 %d 只",
			s.Target.Code, s.Target.PriceBaseClose, s.Target.LimitPrice, s.Target.QtyHint, len(s.Target.WatchList))
		for i, w := range s.Target.WatchList {
			if i >= 5 {
				break
			}
			fmt.Fprintf(&sb, "\n%d. %s 收盘 %.2f 挂 %.2f", w.Rank, w.Code, w.SignalClose, w.LimitPrice)
		}
		return sb.String(), nil
	case "get_ledger":
		if len(s.Ledger) == 0 {
			return "最近无成交流水", nil
		}
		var sb strings.Builder
		for i, r := range s.Ledger {
			if i >= 6 {
				break
			}
			fmt.Fprintf(&sb, "\n%s %s %s %.2f × %d 已实现 %+.2f", r.Date, r.Code, r.Action, r.Price, r.Qty, r.Realized)
		}
		return strings.TrimSpace(sb.String()), nil
	case "get_messages":
		if len(s.Messages) == 0 {
			return "站内信为空", nil
		}
		var sb strings.Builder
		for i, m := range s.Messages {
			if i >= 5 {
				break
			}
			fmt.Fprintf(&sb, "\n[%s] %s：%s", m.Title, m.EventCode, m.Content)
		}
		return strings.TrimSpace(sb.String()), nil
	case "get_news":
		c := s.News.Counts
		return fmt.Sprintf("%s 消息面（滞后 %d 天）：利好 %d 利空 %d 风险 %d 关注 %d",
			s.News.Day, s.News.Stale, c.Bullish, c.Bearish, c.Risk, c.Watch), nil
	case "get_metrics":
		raw, _ := json.Marshal(s.Metrics)
		return "8010 在线，" + string(raw), nil
	case "get_quote":
		code := strArg(args, "code")
		if code == "" {
			code = s.State.Holding.Code
		}
		if code == "" {
			return "当前没有持仓代码可查行情", nil
		}
		if s.HasQuote && s.Quote.Code == code {
			return fmt.Sprintf("%s 现价 %.2f 涨跌 %+.2f%% 今日 %.2f~%.2f 时间 %s",
				code, s.Quote.Price, s.Quote.ChangePct, s.Quote.Low, s.Quote.High, s.Quote.Time), nil
		}
		q, err := fetchQuote(code)
		if err != nil {
			return "行情暂时取不到", nil
		}
		return fmt.Sprintf("%s 现价 %.2f 涨跌 %+.2f%% 今日 %.2f~%.2f", code, q.Price, q.ChangePct, q.Low, q.High), nil
	case "open_console":
		return "已向用户提议打开控制台", &ProposedAction{Type: "open_console", Label: "打开控制台"}
	case "set_reminder":
		text := strArg(args, "text")
		if text == "" {
			return "提醒内容为空", nil
		}
		due := parseDueAt(strArg(args, "due_at"))
		if due == "" {
			due = parseDueAt(q)
		}
		r := b.mem.addReminder(text, due)
		if due == "" {
			return "已记下待办：" + r.Text, nil
		}
		return "已设定提醒：" + r.Text + "（" + due + "）", nil
	case "speak":
		text := strArg(args, "text")
		if text == "" {
			text = strArg(args, "reply")
		}
		if text != "" {
			speakText(text)
		}
		return "已播报", nil
	case "analyze_holding":
		if b.advice != nil {
			return b.advice(s, strArg(args, "code")), nil
		}
		return "分析数据暂时不可用", nil
	case "get_em_positions", "refresh_em_positions":
		if b.em != nil {
			return b.em(name == "refresh_em_positions"), nil
		}
		return "东方财富持仓数据暂时不可用", nil
	}
	if strings.HasPrefix(name, "mcp_") && b.mcp != nil {
		out, err := b.mcp.Call(name, args)
		if err != nil {
			return "调用失败：" + err.Error(), nil
		}
		return out, nil
	}
	return "未知工具", nil
}

// parseDueAt accepts RFC3339 or simple "N分钟后" / "N小时后" forms.
func parseDueAt(s string) string {
	s = strings.TrimSpace(s)
	if s == "" {
		return ""
	}
	now := time.Now()
	// Relative forms first: models sometimes hallucinate a stale RFC3339 date.
	re := regexp.MustCompile(`(\d+)\s*(分钟|小时|分|时)`)
	if m := re.FindStringSubmatch(s); len(m) == 3 {
		n, _ := strconv.Atoi(m[1])
		d := time.Minute
		if strings.Contains(m[2], "小时") || m[2] == "时" {
			d = time.Hour
		}
		return now.Add(time.Duration(n) * d).Format(time.RFC3339)
	}
	if t, err := time.Parse(time.RFC3339, s); err == nil && t.After(now.Add(-time.Minute)) {
		return t.Format(time.RFC3339)
	}
	return ""
}
