package main

import (
	"bufio"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"golang.org/x/text/encoding/simplifiedchinese"
)

const (
	apiBaseDefault = "http://127.0.0.1:8010"
	envPath        = "/data/work/SelectStock/stock_selector_api/.env"
	adminUserIDDef = "b6796168ba9f412cbb01d165f11befa9"
	// Cloudflare (in front of www.luro.uno) rejects scripted clients with
	// "error code: 1010" when no browser-like User-Agent is sent.
	browserUA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

// Config is the small persistent state of the desktop assistant.
// It never touches the paper-trading book.
type Config struct {
	APIBase    string `json:"api_base"`
	AdminID    string `json:"admin_id"`
	Token      string `json:"token,omitempty"`       // access token for remote / Windows clients
	ConsoleURL string `json:"console_url,omitempty"` // used by "打开控制台" action
	LLMURL     string `json:"llm_url,omitempty"`     // OpenAI-compatible endpoint (empty = local rules only)
	LLMModel   string `json:"llm_model,omitempty"`
	LLMAPIKey  string `json:"llm_api_key,omitempty"` // Bearer key for cloud OpenAI-compatible APIs
	Notify     *bool  `json:"notify,omitempty"`      // desktop notifications on/off (default on)
	Voice      *bool  `json:"voice,omitempty"`       // spoken replies / alerts (default on on Linux)
	Daily      *bool  `json:"daily,omitempty"`       // fixed-time daily routines (default on)
	// MCPServers lists external stdio MCP tools (e.g. browser-mcp). Absent
	// key = auto-detect browser-mcp on this machine; {} = no external tools.
	MCPServers map[string]MCPServerConfig `json:"mcp_servers,omitempty"`
	// EMMonitor configures background monitoring of real positions in the
	// EastMoney desktop client (nil = defaults: enabled, 5/30 min, ±3%/5pp).
	EMMonitor *EMMonitorConfig `json:"em_monitor,omitempty"`
	// RealT configures the read-only real-account 做T (高抛低吸) assistant.
	// Nil = defaults (25% of available holdings per round, fee floor 5 CNY).
	RealT *TConfig `json:"real_t,omitempty"`
	X         int              `json:"x"`
	Y         int              `json:"y"`
	Expanded  bool             `json:"expanded"`
	TopMost   bool             `json:"topmost"`
}

func (c Config) notificationsOn() bool {
	return c.Notify == nil || *c.Notify
}

func (c Config) dailyOn() bool {
	return c.Daily == nil || *c.Daily
}

func (c Config) consoleURL() string {
	if c.ConsoleURL != "" {
		return c.ConsoleURL
	}
	return "https://www.luro.uno"
}

func configPath() string {
	dir, err := os.UserConfigDir()
	if err != nil {
		dir = filepath.Join(os.Getenv("HOME"), ".config")
	}
	p := filepath.Join(dir, "selectstock-assistant")
	_ = os.MkdirAll(p, 0700)
	return filepath.Join(p, "config.json")
}

func loadConfig() Config {
	cfg := Config{
		APIBase: apiBaseDefault,
		AdminID: adminUserIDDef,
		TopMost: true,
	}
	b, err := os.ReadFile(configPath())
	if err == nil {
		_ = json.Unmarshal(b, &cfg)
	}
	if v := os.Getenv("SELECTSTOCK_API_BASE"); v != "" {
		cfg.APIBase = v
	}
	if v := os.Getenv("SELECTSTOCK_API_TOKEN"); v != "" {
		cfg.Token = v
	}
	if v := os.Getenv("SELECTSTOCK_CONSOLE_URL"); v != "" {
		cfg.ConsoleURL = v
	}
	if v := os.Getenv("SELECTSTOCK_LLM_URL"); v != "" {
		cfg.LLMURL = v
	}
	if v := os.Getenv("SELECTSTOCK_LLM_MODEL"); v != "" {
		cfg.LLMModel = v
	}
	if v := os.Getenv("SELECTSTOCK_LLM_API_KEY"); v != "" {
		cfg.LLMAPIKey = v
	} else if cfg.LLMAPIKey == "" {
		cfg.LLMAPIKey = os.Getenv("OPENAI_API_KEY")
	}
	if v := strings.TrimSpace(os.Getenv("SELECTSTOCK_DAILY")); v == "0" || strings.EqualFold(v, "off") {
		off := false
		cfg.Daily = &off
	} else if v == "1" || strings.EqualFold(v, "on") {
		on := true
		cfg.Daily = &on
	}
	if cfg.APIBase == "" {
		cfg.APIBase = apiBaseDefault
	}
	if cfg.AdminID == "" {
		cfg.AdminID = adminUserIDDef
	}
	if cfg.MCPServers == nil {
		cfg.MCPServers = defaultMCPServers()
	}
	return cfg
}

// saveConfig persists UI-managed state (position, expanded, notify, voice) while
// preserving externally edited fields (LLM endpoint/key, API token, etc.).
// Without this merge, a running instance's OnClose WriteFile would clobber
// changes made by set-llm.sh or by the user editing config.json.
func saveConfig(cfg Config) {
	p := configPath()
	if b, err := os.ReadFile(p); err == nil {
		var disk Config
		if json.Unmarshal(b, &disk) == nil {
			if disk.APIBase != "" {
				cfg.APIBase = disk.APIBase
			}
			if disk.AdminID != "" {
				cfg.AdminID = disk.AdminID
			}
			cfg.Token = disk.Token
			cfg.ConsoleURL = disk.ConsoleURL
			cfg.LLMURL = disk.LLMURL
			cfg.LLMModel = disk.LLMModel
			cfg.LLMAPIKey = disk.LLMAPIKey
			if disk.MCPServers != nil {
				cfg.MCPServers = disk.MCPServers
			}
			if disk.EMMonitor != nil {
				cfg.EMMonitor = disk.EMMonitor
			}
		}
	}
	out, _ := json.MarshalIndent(cfg, "", "  ")
	_ = os.WriteFile(p, out, 0600)
}

// readJWTSecret returns the backend signing key when it is locally available
// (Linux host running 8010). Remote / Windows clients do NOT need the secret:
// they use a long-lived read-only token generated on the host instead.
func readJWTSecret() string {
	if v := strings.TrimSpace(os.Getenv("SELECTSTOCK_JWT_SECRET")); v != "" {
		return v
	}
	f, err := os.Open(envPath)
	if err != nil {
		return ""
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if strings.HasPrefix(line, "JWT_SECRET") {
			parts := strings.SplitN(line, "=", 2)
			if len(parts) == 2 {
				v := strings.TrimSpace(parts[1])
				v = strings.Trim(v, "\"'")
				if v != "" {
					return v
				}
			}
		}
	}
	return ""
}

func b64url(b []byte) string {
	return strings.TrimRight(base64.URLEncoding.EncodeToString(b), "=")
}

// signAccessToken creates an access token accepted by 8010.
// ttlSeconds controls validity (host auto-sign uses 1h; remote token 90d).
// The assistant only ever issues GET requests; backend privileges follow
// the account identified by userID.
func signAccessToken(userID, secret string, ttlSeconds int64) string {
	now := time.Now().Unix()
	head := b64url([]byte(`{"alg":"HS256","typ":"JWT"}`))
	body := b64url([]byte(fmt.Sprintf(
		`{"sub":"uid:%s","type":"access","iat":%d,"exp":%d}`,
		userID, now, now+ttlSeconds)))
	signingInput := head + "." + body
	mac := hmac.New(sha256.New, []byte(secret))
	mac.Write([]byte(signingInput))
	return signingInput + "." + b64url(mac.Sum(nil))
}

type apiClient struct {
	cfg    Config
	secret string
	http   *http.Client
	token  string
	expAt  time.Time
}

func newAPIClient(cfg Config) *apiClient {
	return &apiClient{
		cfg:    cfg,
		secret: readJWTSecret(),
		http:   &http.Client{Timeout: 10 * time.Second},
	}
}

func (c *apiClient) accessToken() string {
	if c.cfg.Token != "" {
		return c.cfg.Token
	}
	if c.secret == "" {
		return ""
	}
	if c.token == "" || time.Now().After(c.expAt.Add(-2*time.Minute)) {
		c.token = signAccessToken(c.cfg.AdminID, c.secret, 3600)
		c.expAt = time.Now().Add(55 * time.Minute)
	}
	return c.token
}

type apiEnvelope struct {
	Success bool            `json:"success"`
	Code    int             `json:"code"`
	Message string          `json:"message"`
	Data    json.RawMessage `json:"data"`
}

func (c *apiClient) get(path string, out any) error {
	return c.doJSON(http.MethodGet, path, nil, out)
}

// doJSON performs an authenticated JSON request against the SelectStock API.
// Only the position-sync code path issues writes (PUT/POST/DELETE); every
// other caller stays read-only.
func (c *apiClient) doJSON(method, path string, body any, out any) error {
	var reader io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return err
		}
		reader = strings.NewReader(string(raw))
	}
	req, err := http.NewRequest(method, c.cfg.APIBase+path, reader)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+c.accessToken())
	req.Header.Set("User-Agent", browserUA)
	req.Header.Set("Accept", "application/json")
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		return err
	}
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(raw)))
	}
	var env apiEnvelope
	if err := json.Unmarshal(raw, &env); err != nil {
		return err
	}
	if !env.Success && env.Code != 0 {
		return errors.New(env.Message)
	}
	if out != nil && len(env.Data) > 0 && string(env.Data) != "null" {
		return json.Unmarshal(env.Data, out)
	}
	return nil
}

// ---------- Data models (read-only mirrors of 8010 responses) ----------

type Holding struct {
	Code      string  `json:"code"`
	Name      string  `json:"name"`
	Qty       int     `json:"qty"`
	OrigQty   int     `json:"orig_qty"`
	SoldQty   int     `json:"sold_qty"`
	Entry     float64 `json:"entry"`
	CostBasis float64 `json:"cost_basis"`
	BuyDate   string  `json:"buy_date"`
	SignalDay string  `json:"signal_day"`
}

type PaperState struct {
	Cash        float64 `json:"cash"`
	StartEquity float64 `json:"start_equity"`
	Started     string  `json:"started"`
	Holding     Holding `json:"holding"`
}

type PaperOrder struct {
	GeneratedAt    string  `json:"generated_at"`
	SignalDay      string  `json:"signal_day"`
	Code           string  `json:"code"`
	Name           string  `json:"name"`
	Rank           int     `json:"rank"`
	Score          float64 `json:"score"`
	ChgPct         float64 `json:"chg_pct"`
	PriceBaseClose float64 `json:"price_base_close"`
	LimitPrice     float64 `json:"limit_price"`
	Qty            int     `json:"qty"`
	Amount         float64 `json:"amount"`
}

type WatchItem struct {
	Code        string  `json:"code"`
	Name        string  `json:"name"`
	Rank        int     `json:"rank"`
	SignalClose float64 `json:"signal_close"`
	LimitPrice  float64 `json:"limit_price"`
	BuyDip      float64 `json:"buy_dip"`
	IsOrder     bool    `json:"is_order"`
}

type PaperTarget struct {
	Code           string      `json:"code"`
	Name           string      `json:"name"`
	SignalDay      string      `json:"signal_day"`
	PrevClose      float64     `json:"prev_close"`
	PriceBaseClose float64     `json:"price_base_close"`
	LimitPrice     float64     `json:"limit_price"`
	QtyHint        int         `json:"qty_hint"`
	Done           bool        `json:"done"`
	Skipped        bool        `json:"skipped"`
	WatchList      []WatchItem `json:"watch_list"`
}

type LedgerRow struct {
	Date      string  `json:"date"`
	Code      string  `json:"code"`
	Name      string  `json:"name"`
	Action    string  `json:"action"`
	Price     float64 `json:"price"`
	Qty       int     `json:"qty"`
	Realized  float64 `json:"realized"`
	CashAfter float64 `json:"cash_after"`
	Voided    bool    `json:"voided"`
}

type LedgerResp struct {
	Items          []LedgerRow `json:"items"`
	Total          int         `json:"total"`
	VoidedExcluded int         `json:"voided_excluded"`
}

type MessageItem struct {
	Title      string `json:"title"`
	Content    string `json:"content"`
	ReadStatus bool   `json:"read_status"`
	CreatedAt  string `json:"created_at"`
	EventCode  string `json:"event_code"`
}

type MessagesResp struct {
	Items []MessageItem `json:"items"`
}

type NewsDaily struct {
	Day    string `json:"day"`
	Stale  int    `json:"stale_days"`
	Counts struct {
		Bullish int `json:"bullish"`
		Bearish int `json:"bearish"`
		Risk    int `json:"risk"`
		Watch   int `json:"watch"`
	} `json:"counts"`
}

type SystemMetrics struct {
	CPU    any `json:"cpu"`
	Memory any `json:"memory"`
	Disk   any `json:"disk"`
}

type Quote struct {
	Name      string
	Code      string
	Price     float64
	PrevClose float64
	ChangePct float64
	High      float64
	Low       float64
	Time      string
}

// fetchQuote reads Tencent's public realtime quote (GBK on the wire;
// numeric fields are ASCII so we parse them directly).
func fetchQuote(code string) (Quote, error) {
	prefix := "sh"
	if strings.HasPrefix(code, "0") || strings.HasPrefix(code, "3") {
		prefix = "sz"
	}
	if strings.HasPrefix(code, "8") || strings.HasPrefix(code, "4") {
		prefix = "bj"
	}
	url := "http://qt.gtimg.cn/q=" + prefix + code
	resp, err := (&http.Client{Timeout: 4 * time.Second}).Get(url)
	if err != nil {
		return Quote{}, err
	}
	defer resp.Body.Close()
	b, err := io.ReadAll(resp.Body)
	if err != nil {
		return Quote{}, err
	}
	s := string(b)
	start := strings.Index(s, `="`)
	end := strings.Index(s, `";`)
	if start < 0 || end < start {
		return Quote{}, errors.New("quote format")
	}
	parts := strings.Split(s[start+2:end], "~")
	if len(parts) < 35 {
		return Quote{}, errors.New("quote too short")
	}
	num := func(i int) float64 {
		v, _ := strconv.ParseFloat(strings.TrimSpace(parts[i]), 64)
		return v
	}
	name := ""
	if dec, derr := simplifiedchinese.GBK.NewDecoder().Bytes([]byte(parts[1])); derr == nil {
		name = strings.TrimSpace(string(dec))
	}
	return Quote{
		Name:      name,
		Code:      code,
		Price:     num(3),
		PrevClose: num(4),
		ChangePct: num(32),
		High:      num(33),
		Low:       num(34),
		Time:      parts[30],
	}, nil
}

// Snapshot is the single aggregated read-only view used by the UI and assistant.
type Snapshot struct {
	UpdatedAt time.Time
	APIOnline bool
	State     PaperState
	Order     PaperOrder
	Target    PaperTarget
	Ledger    []LedgerRow
	Messages  []MessageItem
	News      NewsDaily
	Metrics   SystemMetrics
	Quote     Quote
	HasQuote  bool
	LastError string
}

func (c *apiClient) poll() Snapshot {
	snap := Snapshot{UpdatedAt: time.Now()}
	var errs []string
	if err := c.get("/api/v1/paper-book/state", &snap.State); err != nil {
		errs = append(errs, "state:"+err.Error())
	} else {
		snap.APIOnline = true
	}
	_ = c.get("/api/v1/paper-book/order", &snap.Order)
	_ = c.get("/api/v1/paper-book/target", &snap.Target)
	var led LedgerResp
	if err := c.get("/api/v1/paper-book/ledger?page=1&size=6", &led); err == nil {
		snap.Ledger = led.Items
	}
	var msgs MessagesResp
	if err := c.get("/api/v1/messages", &msgs); err == nil {
		snap.Messages = msgs.Items
	}
	_ = c.get("/api/v1/news/daily", &snap.News)
	_ = c.get("/api/v1/system/metrics", &snap.Metrics)

	if code := snap.State.Holding.Code; code != "" {
		if q, err := fetchQuote(code); err == nil && q.Price > 0 {
			snap.Quote = q
			snap.HasQuote = true
		}
	}
	snap.LastError = strings.Join(errs, "; ")
	return snap
}

// Equity computes total account equity using the realtime quote when available.
func (s *Snapshot) Equity() float64 {
	h := s.State.Holding
	if h.Qty <= 0 {
		return s.State.Cash
	}
	price := s.Quote.Price
	if price <= 0 {
		price = h.CostBasis
	}
	return s.State.Cash + price*float64(h.Qty)
}

func (s *Snapshot) PnL() (float64, float64) {
	h := s.State.Holding
	if h.Qty <= 0 || h.CostBasis <= 0 {
		return 0, 0
	}
	price := s.Quote.Price
	if price <= 0 {
		price = h.CostBasis
	}
	diff := price - h.CostBasis
	return diff * float64(h.Qty), diff / h.CostBasis * 100
}

// Bubble returns the one-line status shown under the mascot when collapsed.
func (s *Snapshot) Bubble() string {
	if !s.APIOnline {
		return "接口还没连上，稍等我再试试…"
	}
	h := s.State.Holding
	if h.Qty > 0 {
		amt, pct := s.PnL()
		sign := "+"
		if amt < 0 {
			sign = ""
		}
		return fmt.Sprintf("持仓 %s %s%.0f (%s%.2f%%)", h.Code, sign, amt, sign, pct)
	}
	if s.Order.Code != "" {
		return fmt.Sprintf("明日低吸 %s @ %.2f", s.Order.Code, s.Order.LimitPrice)
	}
	return "今天空仓，随时待命～"
}

// SummaryLines builds the compact overview shown in the expanded panel.
func (s *Snapshot) SummaryLines() []string {
	var out []string
	total := s.Equity()
	base := s.State.StartEquity
	if base <= 0 {
		base = 25000
	}
	totalPct := (total - base) / base * 100
	out = append(out, fmt.Sprintf("权益 ¥%.2f  (%+.2f%%)  现金 ¥%.2f", total, totalPct, s.State.Cash))
	h := s.State.Holding
	if h.Qty > 0 {
		amt, pct := s.PnL()
		price := s.Quote.Price
		if price <= 0 {
			price = h.CostBasis
		}
		out = append(out, fmt.Sprintf("持仓 %s %d股  现价 %.2f  成本 %.4f", h.Code, h.Qty, price, h.CostBasis))
		out = append(out, fmt.Sprintf("浮动盈亏 %+.2f 元 (%+.2f%%)  买入日 %s", amt, pct, h.BuyDate))
	} else {
		out = append(out, "当前空仓")
	}
	if s.Order.Code != "" {
		out = append(out, fmt.Sprintf("明日委托 %s  限价 %.2f  %d股  预估 ¥%.0f",
			s.Order.Code, s.Order.LimitPrice, s.Order.Qty, s.Order.Amount))
	}
	if s.Target.Code != "" {
		out = append(out, fmt.Sprintf("盯价目标 %s  昨收 %.2f  低吸 %.2f",
			s.Target.Code, s.Target.PriceBaseClose, s.Target.LimitPrice))
	}
	if len(s.Messages) > 0 {
		m := s.Messages[0]
		title := m.Title
		if title == "" {
			title = m.EventCode
		}
		out = append(out, "最新消息: "+title+" — "+m.Content)
	}
	return out
}
