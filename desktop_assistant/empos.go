package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

// EMMonitorConfig controls background monitoring of the real positions shown
// in the EastMoney desktop client. The monitor is strictly read-only: it only
// clicks the 资金持仓 tab and OCRs the screenshot, never places/cancels orders.
type EMMonitorConfig struct {
	Enabled             *bool   `json:"enabled,omitempty"`
	IntervalMin         int     `json:"interval_min,omitempty"`           // refresh cadence during trading hours (default 5)
	OffHoursIntervalMin int     `json:"off_hours_interval_min,omitempty"` // refresh cadence after hours (default 30)
	AlertPct            float64 `json:"alert_pct,omitempty"`              // intraday move alert threshold in percent (default 3)
	PnLStepPct          float64 `json:"pnl_step_pct,omitempty"`           // PnL percentage-point step alert (default 5)
}

func (c EMMonitorConfig) enabled() bool { return c.Enabled == nil || *c.Enabled }
func (c EMMonitorConfig) intervalMin() int {
	if c.IntervalMin > 0 {
		return c.IntervalMin
	}
	return 5
}
func (c EMMonitorConfig) offHoursIntervalMin() int {
	if c.OffHoursIntervalMin > 0 {
		return c.OffHoursIntervalMin
	}
	return 30
}
func (c EMMonitorConfig) alertPct() float64 {
	if c.AlertPct > 0 {
		return c.AlertPct
	}
	return 3
}
func (c EMMonitorConfig) pnlStepPct() float64 {
	if c.PnLStepPct > 0 {
		return c.PnLStepPct
	}
	return 5
}

// EMPosition is one row of the 资金持仓 table.
type EMPosition struct {
	Code        string  `json:"code"`
	Name        string  `json:"name"`
	Qty         int     `json:"qty"`
	Avail       int     `json:"avail"`
	Cost        float64 `json:"cost"`
	Price       float64 `json:"price"`
	PnL         float64 `json:"pnl"`
	PnLPct      float64 `json:"pnl_pct"`
	DayPnL      float64 `json:"day_pnl"`
	MarketValue float64 `json:"market_value"`
	Market      string  `json:"market,omitempty"`
}

// EMPositionBook is the latest snapshot read from the EastMoney positions tab.
type EMPositionBook struct {
	UpdatedAt   time.Time    `json:"updated_at"`
	LiveAt      time.Time    `json:"live_at,omitempty"`
	TotalAssets float64      `json:"total_assets"`
	MarketValue float64      `json:"market_value"`
	Cash        float64      `json:"cash"`
	TotalPnL    float64      `json:"total_pnl"`
	DayPnL      float64      `json:"day_pnl"`
	Positions   []EMPosition `json:"positions"`
	Shot        string       `json:"shot,omitempty"`
	SyncedAt    time.Time    `json:"synced_at,omitempty"`
	SyncErr     string       `json:"sync_err,omitempty"`
}

func emPositionsPath() string {
	return filepath.Join(filepath.Dir(configPath()), "em_positions.json")
}

func loadEMBook() (EMPositionBook, bool) {
	var b EMPositionBook
	raw, err := os.ReadFile(emPositionsPath())
	if err != nil {
		return b, false
	}
	if json.Unmarshal(raw, &b) != nil || b.UpdatedAt.IsZero() {
		return b, false
	}
	return b, true
}

func saveEMBook(b EMPositionBook) {
	out, err := json.MarshalIndent(b, "", "  ")
	if err != nil {
		return
	}
	p := emPositionsPath()
	tmp := p + ".tmp"
	if os.WriteFile(tmp, out, 0600) != nil {
		return
	}
	_ = os.Rename(tmp, p)
}

// ---------------------------------------------------------------------------
// OCR output parsing
// ---------------------------------------------------------------------------

type ocrTok struct {
	x, y int
	text string
}

var (
	ocrLineRe   = regexp.MustCompile(`^\[(\d+),(\d+)\]\s*(.+)$`)
	sixDigitRe  = regexp.MustCompile(`^\d{6}$`)
	leadingNum  = regexp.MustCompile(`^[-+]?[\d,]+(?:\.\d+)?`)
	summaryPath = regexp.MustCompile(`持仓页截图[:：]\s*(\S+)`)
)

func parseOCRTokens(text string) []ocrTok {
	var toks []ocrTok
	for _, line := range strings.Split(text, "\n") {
		m := ocrLineRe.FindStringSubmatch(strings.TrimSpace(line))
		if m == nil {
			continue
		}
		x, _ := strconv.Atoi(m[1])
		y, _ := strconv.Atoi(m[2])
		toks = append(toks, ocrTok{x: x, y: y, text: strings.TrimSpace(m[3])})
	}
	return toks
}

func absInt(v int) int {
	if v < 0 {
		return -v
	}
	return v
}

func round2(v float64) float64 { return math.Round(v*100) / 100 }

func looseNumber(s string) (float64, bool) {
	s = strings.TrimSpace(s)
	s = strings.ReplaceAll(s, ",", "")
	s = strings.ReplaceAll(s, "，", "")
	s = strings.ReplaceAll(s, "%", "")
	s = strings.ReplaceAll(s, " ", "")
	s = strings.TrimPrefix(s, "+")
	m := leadingNum.FindString(s)
	if m == "" {
		return 0, false
	}
	v, err := strconv.ParseFloat(m, 64)
	if err != nil {
		return 0, false
	}
	return v, true
}

// extractNumAfter parses the number that directly follows label, e.g.
// "总资产20639.85" -> 20639.85. ok is false for bare header cells such as
// "持仓盈亏" that carry no value, so they cannot overwrite real totals.
func extractNumAfter(s, label string) (float64, bool) {
	s = strings.ReplaceAll(s, " ", "")
	s = strings.TrimPrefix(s, label)
	s = strings.TrimLeft(s, ":：")
	return looseNumber(s)
}

var emColAlias = []struct{ key, word string }{
	{"pnl_pct", "持仓盈亏比例"},
	{"day_pct", "当日盈亏比例"},
	{"code", "证券代码"},
	{"name", "证券名称"},
	{"qty", "持仓数量"},
	{"avail", "可用数量"},
	{"cost", "成本价"},
	{"price", "最新价"},
	{"pnl", "持仓盈亏"},
	{"day_pnl", "当日盈亏"},
	{"buy_avg", "买入均价"},
	{"weight", "个股仓位"},
	{"market_value", "最新市值"},
	{"market", "交易市场"},
	{"holder", "股东账号"},
}

// parseEMPositions parses the text returned by the eastmoney-mcp
// `em_positions` tool (RapidOCR lines like "[273,573] 588780") into a
// structured book. Columns are matched to the header row by x coordinate so a
// blank cell (e.g. 可用数量=0 not being OCR'd) does not shift the row.
func parseEMPositions(text string) (EMPositionBook, error) {
	var book EMPositionBook
	if m := summaryPath.FindStringSubmatch(text); len(m) > 1 {
		book.Shot = strings.TrimSpace(m[1])
	}
	toks := parseOCRTokens(text)
	if len(toks) == 0 {
		return book, errors.New("输出里没有 OCR 文字行")
	}
	sort.SliceStable(toks, func(i, j int) bool {
		if toks[i].y != toks[j].y {
			return toks[i].y < toks[j].y
		}
		return toks[i].x < toks[j].x
	})

	// 1. Account summary tokens.
	for _, tk := range toks {
		t := strings.ReplaceAll(tk.text, " ", "")
		switch {
		case strings.HasPrefix(t, "总资产"):
			if v, ok := extractNumAfter(t, "总资产"); ok {
				book.TotalAssets = v
			}
		case strings.HasPrefix(t, "证券市值"):
			if v, ok := extractNumAfter(t, "证券市值"); ok {
				book.MarketValue = v
			}
		case strings.HasPrefix(t, "可用资金"):
			if v, ok := extractNumAfter(t, "可用资金"); ok {
				book.Cash = v
			}
		case strings.HasPrefix(t, "持仓盈亏") && !strings.HasPrefix(t, "持仓盈亏比例"):
			if v, ok := extractNumAfter(t, "持仓盈亏"); ok {
				book.TotalPnL = v
			}
		case strings.HasPrefix(t, "当日参考盈亏"):
			if v, ok := extractNumAfter(t, "当日参考盈亏"); ok {
				book.DayPnL = v
			}
		}
	}

	// 2. Group tokens into visual rows (OCR baselines vary by a few pixels).
	type ocrRow struct {
		y    int
		toks []ocrTok
	}
	var rows []ocrRow
	for _, tk := range toks {
		if n := len(rows); n > 0 && absInt(tk.y-rows[n-1].y) <= 6 {
			rows[n-1].toks = append(rows[n-1].toks, tk)
			continue
		}
		rows = append(rows, ocrRow{y: tk.y, toks: []ocrTok{tk}})
	}

	// 3. Find the table header and column x positions.
	cols := map[string]int{}
	headerRow := -1
	for ri, r := range rows {
		local := map[string]int{}
		for _, tk := range r.toks {
			for _, a := range emColAlias {
				if strings.Contains(tk.text, a.word) {
					if _, dup := local[a.key]; !dup {
						local[a.key] = tk.x
					}
					break
				}
			}
		}
		if local["code"] > 0 && local["qty"] > 0 && local["price"] > 0 {
			cols = local
			headerRow = ri
			break
		}
	}
	if headerRow < 0 {
		return book, errors.New("未找到持仓表头（证券代码/持仓数量/最新价）")
	}
	type colRef struct {
		key string
		x   int
	}
	var refs []colRef
	for k, x := range cols {
		refs = append(refs, colRef{k, x})
	}

	// 4. Data rows: a row starting with a 6-digit code in the code column.
	for ri := headerRow + 1; ri < len(rows); ri++ {
		r := rows[ri]
		code := ""
		for _, tk := range r.toks {
			if sixDigitRe.MatchString(tk.text) && absInt(tk.x-cols["code"]) <= 25 {
				code = tk.text
				break
			}
		}
		if code == "" {
			continue
		}
		pos := EMPosition{Code: code}
		for _, tk := range r.toks {
			if tk.text == code && absInt(tk.x-cols["code"]) <= 25 {
				continue
			}
			bestKey, bestDist := "", 1<<30
			for _, c := range refs {
				if d := absInt(tk.x - c.x); d < bestDist {
					bestDist, bestKey = d, c.key
				}
			}
			if bestKey == "" || bestDist > 48 {
				continue
			}
			switch bestKey {
			case "name":
				pos.Name = strings.TrimSuffix(tk.text, ".")
			case "qty":
				if v, ok := looseNumber(tk.text); ok {
					pos.Qty = int(math.Round(v))
				}
			case "avail":
				if v, ok := looseNumber(tk.text); ok {
					pos.Avail = int(math.Round(v))
				}
			case "cost":
				pos.Cost, _ = looseNumber(tk.text)
			case "price":
				pos.Price, _ = looseNumber(tk.text)
			case "pnl":
				pos.PnL, _ = looseNumber(tk.text)
			case "pnl_pct":
				pos.PnLPct, _ = looseNumber(tk.text)
			case "day_pnl":
				pos.DayPnL, _ = looseNumber(tk.text)
			case "market_value":
				pos.MarketValue, _ = looseNumber(tk.text)
			case "market":
				pos.Market = tk.text
			}
		}
		if pos.Qty <= 0 {
			continue
		}
		book.Positions = append(book.Positions, pos)
	}
	// Summary lines may be split differently or missing on a partly rendered
	// page; derive totals from the rows as a fallback.
	if book.MarketValue == 0 && len(book.Positions) > 0 {
		for _, p := range book.Positions {
			book.MarketValue += p.MarketValue
			book.TotalPnL += p.PnL
			book.DayPnL += p.DayPnL
		}
		book.MarketValue = round2(book.MarketValue)
		book.TotalPnL = round2(book.TotalPnL)
		book.DayPnL = round2(book.DayPnL)
	}
	return book, nil
}

// withQuotes overlays live Tencent quotes on top of the OCR book, recomputing
// market value and PnL for display and alerting.
func (b EMPositionBook) withQuotes(qs map[string]Quote, now time.Time) EMPositionBook {
	out := b
	out.Positions = append([]EMPosition(nil), b.Positions...)
	changed := false
	var mv, pnl, day float64
	for i := range out.Positions {
		p := &out.Positions[i]
		if q, ok := qs[p.Code]; ok && q.Price > 0 {
			p.Price = q.Price
			if p.Qty > 0 {
				p.MarketValue = round2(q.Price * float64(p.Qty))
				if p.Cost > 0 {
					p.PnL = round2((q.Price - p.Cost) * float64(p.Qty))
					p.PnLPct = (q.Price/p.Cost - 1) * 100
				}
				if q.PrevClose > 0 {
					p.DayPnL = round2((q.Price - q.PrevClose) * float64(p.Qty))
				}
			}
			changed = true
		}
		mv += p.MarketValue
		pnl += p.PnL
		day += p.DayPnL
	}
	if changed {
		out.MarketValue = round2(mv)
		out.TotalPnL = round2(pnl)
		out.DayPnL = round2(day)
		if out.Cash > 0 {
			out.TotalAssets = round2(out.Cash + out.MarketValue)
		}
		out.LiveAt = now
	}
	return out
}

// Summary renders the book as a compact multi-line Chinese report.
func (b EMPositionBook) Summary() string {
	if b.UpdatedAt.IsZero() {
		return "还没有东方财富实盘持仓数据。"
	}
	stamp := "OCR 更新 " + b.UpdatedAt.Format("01-02 15:04:05")
	if !b.LiveAt.IsZero() {
		stamp += "，实时价 " + b.LiveAt.Format("15:04:05")
	}
	if !b.SyncedAt.IsZero() && b.SyncErr == "" {
		stamp += "，已写入数据库 " + b.SyncedAt.Format("15:04:05")
	} else if b.SyncErr != "" {
		stamp += "，写数据库失败"
	}
	var sb strings.Builder
	fmt.Fprintf(&sb, "东方财富实盘持仓（%s）\n", stamp)
	fmt.Fprintf(&sb, "总资产 %.2f｜市值 %.2f｜可用 %.2f｜持仓盈亏 %+.2f｜当日 %+.2f\n",
		b.TotalAssets, b.MarketValue, b.Cash, b.TotalPnL, b.DayPnL)
	if len(b.Positions) == 0 {
		sb.WriteString("当前空仓。")
		return strings.TrimRight(sb.String(), "\n")
	}
	for i, p := range b.Positions {
		fmt.Fprintf(&sb, "\n%d. %s %s %d 股", i+1, p.Code, p.Name, p.Qty)
		if p.Avail > 0 && p.Avail != p.Qty {
			fmt.Fprintf(&sb, "（可用 %d）", p.Avail)
		}
		fmt.Fprintf(&sb, "｜成本 %.3f｜现价 %.3f｜市值 %.2f｜浮动 %+.2f (%+.2f%%)",
			p.Cost, p.Price, p.MarketValue, p.PnL, p.PnLPct)
		if p.DayPnL != 0 {
			fmt.Fprintf(&sb, "｜今日 %+.2f", p.DayPnL)
		}
	}
	return sb.String()
}

// ---------------------------------------------------------------------------
// Alerts
// ---------------------------------------------------------------------------

type emAlertBuckets struct {
	Day      string
	Move     map[string]int
	PnL      map[string]int
	Approach map[string]int // breakeven proximity bucket per code (0 far .. 3 at/above cost)
}

// breakevenBucket classifies how close a position is to its cost (breakeven).
func breakevenBucket(pnlPct float64) int {
	switch {
	case pnlPct >= 0:
		return 3
	case pnlPct >= -2:
		return 2
	case pnlPct >= -6:
		return 1
	default:
		return 0
	}
}

// emQuoteAlerts produces deduplicated alerts when a position's intraday move
// crosses a multiple of stepMove percent, or when its PnL percentage crosses a
// multiple of stepPnL percentage points. First observation per code per day
// only establishes the baseline (no alert).
func emQuoteAlerts(book EMPositionBook, quotes map[string]Quote, now time.Time, st *emAlertBuckets,
	stepMove, stepPnL float64, allow func(key string, window time.Duration) bool) []ProactiveEvent {
	day := now.Format("2006-01-02")
	if st.Day != day {
		st.Day = day
		st.Move = map[string]int{}
		st.PnL = map[string]int{}
		st.Approach = map[string]int{}
	}
	if st.Move == nil {
		st.Move = map[string]int{}
	}
	if st.PnL == nil {
		st.PnL = map[string]int{}
	}
	if st.Approach == nil {
		st.Approach = map[string]int{}
	}
	var out []ProactiveEvent
	for _, p := range book.Positions {
		q, ok := quotes[p.Code]
		if !ok || q.Price <= 0 {
			continue
		}
		name := p.Code
		if p.Name != "" {
			name += " " + p.Name
		}
		// Intraday move bucket.
		moveBucket := int(math.Floor(q.ChangePct / stepMove))
		if prev, seen := st.Move[p.Code]; !seen {
			st.Move[p.Code] = moveBucket
		} else if moveBucket != prev {
			st.Move[p.Code] = moveBucket
			if math.Abs(q.ChangePct) >= stepMove {
				key := fmt.Sprintf("em:move:%s:%s:%d", p.Code, day, moveBucket)
				if allow(key, 2*time.Hour) {
					up := q.ChangePct > 0
					title := fmt.Sprintf("%s 日内大跌 %+.2f%%", name, q.ChangePct)
					level := "warn"
					if up {
						title = fmt.Sprintf("%s 日内大涨 %+.2f%%", name, q.ChangePct)
						level = "info"
					}
					out = append(out, ProactiveEvent{
						Key: key, Level: level, Title: title,
						Body:   fmt.Sprintf("现价 %.3f，市值 %.2f，浮动盈亏 %+.2f 元 (%+.2f%%)", q.Price, p.MarketValue, p.PnL, p.PnLPct),
						Advice: "行情来自腾讯实时接口，持仓读自东方财富客户端；只做提醒，不构成买卖指令。",
					})
				}
			}
		}
		// PnL percentage bucket relative to cost.
		if p.Cost > 0 && p.Qty > 0 {
			pnlPct := (q.Price/p.Cost - 1) * 100
			pnlBucket := int(math.Floor(pnlPct / stepPnL))
			if prev, seen := st.PnL[p.Code]; !seen {
				st.PnL[p.Code] = pnlBucket
			} else if pnlBucket != prev {
				st.PnL[p.Code] = pnlBucket
				key := fmt.Sprintf("em:pnl:%s:%s:%d", p.Code, day, pnlBucket)
				if allow(key, time.Hour) {
					worse := pnlBucket < prev
					var title string
					level := "info"
					switch {
					case pnlPct < 0 && worse:
						title = fmt.Sprintf("%s 浮亏扩大到 %.2f%%", name, pnlPct)
						level = "warn"
					case pnlPct < 0:
						title = fmt.Sprintf("%s 亏损收窄至 %.2f%%", name, pnlPct)
					case worse:
						title = fmt.Sprintf("%s 浮盈回落至 %+.2f%%", name, pnlPct)
						level = "warn"
					default:
						title = fmt.Sprintf("%s 浮盈扩大到 %+.2f%%", name, pnlPct)
					}
					out = append(out, ProactiveEvent{
						Key: key, Level: level, Title: title,
						Body:   fmt.Sprintf("现价 %.3f，成本 %.3f，浮动盈亏 %+.2f 元", q.Price, p.Cost, (q.Price-p.Cost)*float64(p.Qty)),
						Advice: "按成本价估算的浮动盈亏变化；如需操作请自行到客户端确认。",
					})
				}
			}
			// Breakeven proximity: the real-account plan is to reduce losses near
			// cost (回本价卖出，不割肉), so watch the approach and the touch.
			bucket := breakevenBucket(pnlPct)
			if prev, seen := st.Approach[p.Code]; !seen {
				st.Approach[p.Code] = bucket
			} else if bucket != prev {
				st.Approach[p.Code] = bucket
				switch bucket {
				case 2:
					key := fmt.Sprintf("em:nearbe:%s:%s", p.Code, day)
					if allow(key, 6*time.Hour) {
						out = append(out, ProactiveEvent{
							Key: key, Level: "info", Title: fmt.Sprintf("%s 接近回本价", name),
							Body:   fmt.Sprintf("现价 %.3f，成本/回本价 %.3f，还差 %+.2f%%；浮动盈亏 %+.2f 元", q.Price, p.Cost, (p.Cost/q.Price-1)*100, (q.Price-p.Cost)*float64(p.Qty)),
							Advice: "实盘口径是回到成本价附近减亏了结、不割肉；留意是否接近你的回本卖出价。",
						})
					}
				case 3:
					key := fmt.Sprintf("em:breakeven:%s:%s", p.Code, day)
					if allow(key, 6*time.Hour) {
						out = append(out, ProactiveEvent{
							Key: key, Level: "info", Title: fmt.Sprintf("%s 已回到成本价上方", name),
							Body:   fmt.Sprintf("现价 %.3f，成本 %.3f，浮动盈亏 %+.2f 元 (%+.2f%%)", q.Price, p.Cost, (q.Price-p.Cost)*float64(p.Qty), pnlPct),
							Advice: "已回到回本价上方，可按实盘回本纪律考虑减亏了结（不割肉）；只做提醒，不代下单。",
						})
					}
				}
			}
		}
	}
	return out
}

// diffEMBooks reports position changes between two OCR snapshots (new rows,
// closed rows, quantity changes).
func diffEMBooks(old, new EMPositionBook) []ProactiveEvent {
	oldMap := map[string]EMPosition{}
	for _, p := range old.Positions {
		oldMap[p.Code] = p
	}
	newMap := map[string]EMPosition{}
	for _, p := range new.Positions {
		newMap[p.Code] = p
	}
	var out []ProactiveEvent
	for _, p := range new.Positions {
		o, ok := oldMap[p.Code]
		if !ok {
			out = append(out, ProactiveEvent{
				Key: "em:new:" + p.Code, Level: "info",
				Title: "实盘新增持仓：" + p.Code + " " + p.Name,
				Body:  fmt.Sprintf("%d 股，成本 %.3f，现价 %.3f，浮动 %+.2f 元", p.Qty, p.Cost, p.Price, p.PnL),
			})
			continue
		}
		if o.Qty != p.Qty {
			out = append(out, ProactiveEvent{
				Key: fmt.Sprintf("em:qty:%s:%d:%d", p.Code, o.Qty, p.Qty), Level: "info",
				Title: "实盘持仓变动：" + p.Code + " " + p.Name,
				Body:  fmt.Sprintf("持仓 %d → %d 股（可用 %d），成本 %.3f，现价 %.3f", o.Qty, p.Qty, p.Avail, p.Cost, p.Price),
			})
		}
	}
	for _, o := range old.Positions {
		if _, ok := newMap[o.Code]; !ok {
			out = append(out, ProactiveEvent{
				Key: "em:gone:" + o.Code, Level: "info",
				Title: "实盘持仓已清空：" + o.Code + " " + o.Name,
				Body:  fmt.Sprintf("原持仓 %d 股已不在持仓列表", o.Qty),
			})
		}
	}
	return out
}

// inTradingSession reports whether t falls inside A-share continuous trading
// hours on a weekday (slightly padded to cover the opening auction).
func inTradingSession(t time.Time) bool {
	if wd := t.Weekday(); wd == time.Saturday || wd == time.Sunday {
		return false
	}
	m := t.Hour()*60 + t.Minute()
	return (m >= 9*60+10 && m <= 11*60+35) || (m >= 13*60 && m <= 15*60+10)
}

// ---------------------------------------------------------------------------
// Tracker
// ---------------------------------------------------------------------------

// emTracker owns the latest EastMoney position book, periodic refresh from
// the em MCP server, live quote overlay and alert dedup state.
type emTracker struct {
	mu        sync.Mutex
	refreshMu sync.Mutex
	mcp    *mcpManager
	client *apiClient
	cfg    EMMonitorConfig

	syncAt      time.Time
	syncAttempt time.Time
	syncErr     string
	lastSync    syncResult

	book     EMPositionBook
	hasBook  bool
	live     EMPositionBook
	hasLive  bool
	quotes   map[string]Quote
	quotesAt time.Time

	lastAttempt time.Time
	lastErr     string
	lastErrLog  time.Time
	failing     bool
	refreshing  bool

	seen    map[string]time.Time
	buckets emAlertBuckets

	// 做T (高抛低吸) state: config, ledger, cached plans & historical bands.
	tMu      sync.Mutex
	tCfg     TConfig
	tState   TState
	tPlans   map[string]TPlan
	tPlansAt time.Time
	tHints   map[string]tHint
	tOpenLow map[string]float64
	tHistDay string
	tHist    map[string]tHistCache
}

func newEMTracker(cfg Config, mcp *mcpManager) *emTracker {
	t := &emTracker{
		mcp:    mcp,
		quotes: map[string]Quote{},
		seen:   map[string]time.Time{},
	}
	if cfg.EMMonitor != nil {
		t.cfg = *cfg.EMMonitor
	}
	if b, ok := loadEMBook(); ok {
		t.book = b
		t.hasBook = true
		t.live = b
		t.hasLive = true
	}
	t.initT(cfg.RealT)
	return t
}

func (t *emTracker) configured() bool {
	return t != nil && t.mcp != nil && t.mcp.hasServer("em")
}

// remote reports whether this client is a remote/Windows instance without the
// local EastMoney MCP bridge: it reads the host's OCR snapshot over the API.
func (t *emTracker) remote() bool {
	if t == nil || t.configured() || t.client == nil {
		return false
	}
	// A remote/Windows client always carries a long-lived API token; a bare
	// local test/offline instance (no token, no em MCP) is neither host nor remote.
	return strings.TrimSpace(t.client.cfg.Token) != "" || strings.TrimSpace(os.Getenv("SELECTSTOCK_API_TOKEN")) != ""
}

// available reports whether real-account features can work on this client,
// either through the local EastMoney MCP bridge (host) or the host API (remote).
func (t *emTracker) available() bool {
	return t != nil && (t.configured() || t.remote())
}

func (t *emTracker) hasData() bool {
	if t == nil {
		return false
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.hasBook
}

// Current returns the latest book with live quotes overlaid when available.
func (t *emTracker) Current() EMPositionBook {
	if t == nil {
		return EMPositionBook{}
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.hasLive {
		return t.live
	}
	if t.hasBook {
		return t.book
	}
	return EMPositionBook{}
}

// allow implements simple per-key dedup windows.
func (t *emTracker) allow(key string, window time.Duration) bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	if last, ok := t.seen[key]; ok && time.Since(last) < window {
		return false
	}
	t.seen[key] = time.Now()
	if len(t.seen) > 120 {
		for k, v := range t.seen {
			if time.Since(v) > 3*time.Hour {
				delete(t.seen, k)
			}
		}
	}
	return true
}

// emNeedsConnect reports whether an error from an em tool means the Windows
// desktop agent is not reachable (so em_connect should be retried first).
func emNeedsConnect(msg string) bool {
	for _, w := range []string{"桌面代理", "心跳", "代理无响应", "没有返回结果", "SSH 已连上但", "SSH 连接", "SSH 连接失败", "未能连接"} {
		if strings.Contains(msg, w) {
			return true
		}
	}
	return false
}

func (t *emTracker) fetchPositions() (string, error) {
	if !t.configured() {
		return "", errors.New("未配置东方财富 MCP（em）")
	}
	call := func(name string) (string, error) {
		out, err := t.mcp.CallFull(name, nil)
		if err == nil && strings.HasPrefix(out, "工具返回错误：") {
			err = errors.New(strings.TrimPrefix(out, "工具返回错误："))
		}
		return out, err
	}
	out, err := call("mcp_em_positions")
	if err != nil && emNeedsConnect(err.Error()) {
		if _, cerr := call("mcp_em_connect"); cerr == nil {
			out, err = call("mcp_em_positions")
		}
	}
	if err != nil {
		return "", err
	}
	return out, nil
}

// Refresh reads the positions tab from the EastMoney client, parses it,
// persists the book and returns change events since the previous snapshot.
func (t *emTracker) Refresh() (EMPositionBook, []ProactiveEvent, error) {
	if t == nil || !t.available() {
		return EMPositionBook{}, nil, errors.New("未配置东方财富 MCP（em）")
	}
	if t.remote() {
		return t.refreshRemote()
	}
	t.refreshMu.Lock()
	defer t.refreshMu.Unlock()

	t.mu.Lock()
	t.lastAttempt = time.Now()
	t.refreshing = true
	t.mu.Unlock()
	defer func() {
		t.mu.Lock()
		t.refreshing = false
		t.mu.Unlock()
	}()

	raw, err := t.fetchPositions()
	if err != nil {
		t.mu.Lock()
		t.lastErr = oneLine(err.Error())
		t.failing = true
		t.mu.Unlock()
		return t.Current(), nil, err
	}
	book, err := parseEMPositions(raw)
	if err != nil {
		t.mu.Lock()
		t.lastErr = "解析持仓失败：" + oneLine(err.Error())
		t.failing = true
		t.mu.Unlock()
		return t.Current(), nil, fmt.Errorf("解析持仓失败：%w", err)
	}
	now := time.Now()
	book.UpdatedAt = now

	t.mu.Lock()
	old, hadOld := t.book, t.hasBook
	// OCR occasionally misses the 数量 cells of a row while the code and other
	// columns are still read (e.g. 002187 1400/1400 dropped from OCR text). Never
	// treat such a row as sold: if the code still appears on the page, carry
	// the previous position forward so totals and alerts stay consistent.
	if hadOld && len(old.Positions) > 0 {
		for _, op := range old.Positions {
			if _, ok := findEMPos(book, op.Code); ok {
				continue
			}
			if op.Code == "" || !strings.Contains(raw, op.Code) {
				continue
			}
			book.Positions = append(book.Positions, op)
			log.Printf("em OCR missed qty for %s; carried forward %d shares from previous snapshot", op.Code, op.Qty)
		}
	}
	wasFailing := t.failing
	t.book = book
	t.hasBook = true
	t.live = book.withQuotes(t.quotes, now)
	t.hasLive = true
	t.lastErr = ""
	t.failing = false
	t.mu.Unlock()
	saveEMBook(book)
	// Push the fresh OCR book into the SelectStock console database so the
	// 持仓页 matches the real brokerage account. Failure must not break OCR.
	if t.client != nil {
		if _, serr := t.syncBookToDB(book); serr != nil {
			log.Printf("em holdings sync to db failed: %v", serr)
		}
	}

	var events []ProactiveEvent
	if wasFailing {
		events = append(events, ProactiveEvent{
			Key: "em:recovered", Level: "info",
			Title: "东方财富持仓恢复更新",
			Body:  fmt.Sprintf("已重新读取到 %d 只持仓（%s）", len(book.Positions), now.Format("15:04:05")),
		})
	}
	if hadOld && !old.UpdatedAt.IsZero() {
		events = append(events, diffEMBooks(old, book)...)
	}
	return t.Current(), events, nil
}

// refreshRemote pulls the host's real-account snapshot (published by the
// host-side OCR monitor) through the read-only API. Used by remote/Windows
// clients that have no local EastMoney MCP bridge.
func (t *emTracker) refreshRemote() (EMPositionBook, []ProactiveEvent, error) {
	var book EMPositionBook
	if err := t.client.get("/api/v1/paper-book/real-account", &book); err != nil {
		t.mu.Lock()
		t.failing = true
		t.lastErr = "读取主机实盘快照失败：" + err.Error()
		t.lastAttempt = time.Now()
		t.mu.Unlock()
		return EMPositionBook{}, nil, errors.New(t.lastErr)
	}
	if book.UpdatedAt.IsZero() || len(book.Positions) == 0 {
		t.mu.Lock()
		t.failing = true
		t.lastErr = "主机暂无实盘持仓快照（东方财富客户端可能未打开）"
		t.lastAttempt = time.Now()
		t.mu.Unlock()
		return EMPositionBook{}, nil, errors.New(t.lastErr)
	}
	t.mu.Lock()
	t.lastAttempt = time.Now()
	old, hadOld := t.book, t.hasBook
	t.book = book
	t.hasBook = true
	t.live = book.withQuotes(t.quotes, time.Now())
	t.hasLive = true
	t.lastErr = ""
	t.failing = false
	t.mu.Unlock()
	var events []ProactiveEvent
	if hadOld && !old.UpdatedAt.IsZero() {
		events = append(events, diffEMBooks(old, book)...)
	}
	return t.Current(), events, nil
}

// CheckQuotes refreshes live quotes for held codes and emits intraday alerts
// when trading. Outside trading hours it only refreshes quotes every 10 min
// so displayed prices stay fresh without hammering the quote API.
func (t *emTracker) CheckQuotes(now time.Time, trading bool) []ProactiveEvent {
	if t == nil {
		return nil
	}
	t.mu.Lock()
	if !t.hasBook {
		t.mu.Unlock()
		return nil
	}
	var codes []string
	for _, p := range t.book.Positions {
		if p.Code != "" {
			codes = append(codes, p.Code)
		}
	}
	qAt := t.quotesAt
	t.mu.Unlock()
	if len(codes) == 0 {
		return nil
	}
	if !trading && !qAt.IsZero() && now.Sub(qAt) < 10*time.Minute {
		return nil
	}
	qs := map[string]Quote{}
	for _, c := range codes {
		if q, err := fetchQuote(c); err == nil && q.Price > 0 {
			qs[c] = q
		}
	}
	if len(qs) == 0 {
		return nil
	}
	t.mu.Lock()
	for c, q := range qs {
		t.quotes[c] = q
	}
	t.quotesAt = now
	cur := t.book.withQuotes(t.quotes, now)
	t.live = cur
	t.hasLive = true
	t.mu.Unlock()
	if !trading {
		return nil
	}
	events := emQuoteAlerts(cur, qs, now, &t.buckets, t.cfg.alertPct(), t.cfg.pnlStepPct(), t.allow)
	events = append(events, t.checkTAlerts(cur, qs, now)...)
	return events
}

// noteRefreshErr logs a refresh failure at most once per 15 minutes so a closed
// EastMoney window does not flood the journal every poll tick.
func (t *emTracker) noteRefreshErr(err error) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if time.Since(t.lastErrLog) < 15*time.Minute {
		return
	}
	t.lastErrLog = time.Now()
	log.Printf("em monitor refresh failed: %v", err)
}

// dueForRefresh decides whether the periodic positions refresh should run.
func (t *emTracker) dueForRefresh(now time.Time, first bool) bool {
	if t == nil {
		return false
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.refreshing {
		return false
	}
	minRetry := 5 * time.Minute
	if inTradingSession(now) {
		minRetry = 2 * time.Minute
	}
	if !t.lastAttempt.IsZero() && now.Sub(t.lastAttempt) < minRetry {
		return false
	}
	if !t.hasBook || t.book.UpdatedAt.IsZero() {
		return true
	}
	if first && now.Sub(t.book.UpdatedAt) > 5*time.Minute {
		return true
	}
	interval := time.Duration(t.cfg.offHoursIntervalMin()) * time.Minute
	if inTradingSession(now) {
		interval = time.Duration(t.cfg.intervalMin()) * time.Minute
	}
	return now.Sub(t.book.UpdatedAt) >= interval
}

// failureEvents warns when refreshes keep failing during trading hours and the
// cached book is getting stale.
func (t *emTracker) failureEvents(now time.Time) []ProactiveEvent {
	if t == nil || !inTradingSession(now) {
		return nil
	}
	t.mu.Lock()
	failing, lastErr, lastOK := t.failing, t.lastErr, t.book.UpdatedAt
	t.mu.Unlock()
	if !failing || now.Sub(lastOK) < 15*time.Minute {
		return nil
	}
	key := "em:stale:" + now.Format("2006-01-02")
	if !t.allow(key, 30*time.Minute) {
		return nil
	}
	return []ProactiveEvent{{
		Key: key, Level: "warn",
		Title:  "东方财富持仓刷新失败",
		Body:   fmt.Sprintf("最近一次成功更新 %s，错误：%s", lastOK.Format("15:04:05"), lastErr),
		Advice: "请检查 Windows 虚拟机是否开机、东方财富客户端是否已登录；恢复后我会自动继续监控。",
	}}
}

// FormatMonitorStatus describes whether monitoring is on and what it watches.
func (t *emTracker) FormatMonitorStatus() string {
	cfg := t.cfg
	state := "已开启"
	if !cfg.enabled() {
		state = "已关闭（em_monitor.enabled=false）"
	}
	return fmt.Sprintf("东方财富实盘持仓监控：%s｜交易时段每 %d 分钟自动刷新、盘后每 %d 分钟｜提醒条件：日内涨跌 ±%.0f%%、浮动盈亏每变动 %.0f 个百分点、接近/回到回本价、持仓数量变化",
		state, cfg.intervalMin(), cfg.offHoursIntervalMin(), cfg.alertPct(), cfg.pnlStepPct())
}

// ---------------------------------------------------------------------------
// Assistant / UI integration
// ---------------------------------------------------------------------------

// emRefreshReply refreshes the EastMoney positions and returns a chat reply.
func (a *Assistant) emRefreshReply() string {
	if a.em == nil || !a.em.available() {
		return "还没有接入东方财富客户端工具（em MCP），读不到实盘持仓。"
	}
	_, events, err := a.em.Refresh()
	if err != nil {
		return "东方财富持仓更新失败了：" + err.Error() + "\n连接恢复后我会按周期自动重试；先给你看上次缓存：\n" + a.em.Current().Summary()
	}
	reply := "已从东方财富客户端更新实盘持仓（只读资金持仓页）：\n" + a.em.Current().Summary()
	reply += "\n" + a.em.SyncStatusLine()
	for _, ev := range events {
		if ev.Title == "实盘新增持仓" || strings.HasPrefix(ev.Key, "em:qty:") || strings.HasPrefix(ev.Key, "em:gone:") {
			reply += "\n" + ev.Title + "：" + ev.Body
		}
	}
	return reply
}

// tryEMCommand handles real-account (EastMoney) position queries. The real
// brokerage account is the assistant's default account: plain questions like
// 「现在持仓怎么样」或「我赚了多少」 go here, while 纸面/影子 questions fall
// through to the SelectStock paper book.
func (a *Assistant) tryEMCommand(q string) (string, bool) {
	if a.em == nil || !a.em.available() {
		return "", false
	}
	if mentionsPaper(q) {
		return "", false
	}
	lower := strings.ToLower(q)
	// Paper-strategy topics (rules, orders, fills, watchlist) stay on the paper book.
	if queryHas(lower, "规则", "口径", "止损", "止盈", "委托", "低吸", "观察池", "盯价", "流水", "成交", "消息", "新闻", "大盘", "买什么") {
		return "", false
	}
	refreshWords := queryHas(lower, "更新", "刷新", "同步", "拉取", "重新读", "重读")
	monitorWords := queryHas(lower, "监控", "盯盘", "盯住", "看着")
	emWords := mentionsEM(q)
	holdingWords := queryHas(lower, "持仓", "账户", "仓位", "总资产", "实盘", "赚了", "亏了", "浮盈", "浮亏", "收益", "权益", "多少钱", "现金", "股票", "资产", "怎么样")

	// Monitor-status questions ("持仓监控" / "看看实盘监控").
	if monitorWords && !refreshWords && (holdingWords || emWords || queryHas(lower, "状态", "在盯")) {
		return a.emMonitorStatusReply(), true
	}
	if !emWords && !holdingWords && !refreshWords {
		return "", false
	}
	book := a.em.Current()
	// Refresh on explicit request, or when an EastMoney-worded query is stale.
	stale := book.UpdatedAt.IsZero() || time.Since(book.UpdatedAt) > 30*time.Minute
	if refreshWords || (emWords && holdingWords && stale) {
		reply := a.emRefreshReply()
		if a.em.cfg.enabled() {
			reply += "\n" + a.em.FormatMonitorStatus()
		}
		return reply, true
	}
	if book.UpdatedAt.IsZero() {
		return "还没有实盘持仓缓存，我正在刷新一次实盘数据…", true
	}
	summary := book.Summary()
	if time.Since(book.UpdatedAt) > 30*time.Minute {
		summary += "\n（持仓数量来自最近一次客户端 OCR；价格已用实时行情覆盖。客户端窗口打不开时只更新价格，不会改数量）"
	}
	return summary + "\n" + a.em.FormatMonitorStatus(), true
}

func (a *Assistant) emMonitorStatusReply() string {
	if a.em == nil || !a.em.available() {
		return "还没有接入东方财富客户端工具（em MCP），暂时无法监控实盘持仓。"
	}
	b := a.em.Current()
	if b.UpdatedAt.IsZero() {
		return "东方财富持仓监控还没拿到数据，请先对我说「更新持仓」。\n" + a.em.FormatMonitorStatus()
	}
	return a.em.FormatMonitorStatus() + "\n" + b.Summary()
}

// mentionsEM reports whether the user is explicitly referring to the real
// brokerage account (as opposed to the SelectStock paper book).
func mentionsEM(q string) bool {
	lower := strings.ToLower(q)
	return queryHas(lower, "东方财富", "东财", "实盘", "券商", "eastmoney", "客户端持仓", "证券账户")
}

// emContext is appended to the LLM system prompt so the model can answer real
// account questions from the cached book and knows the refresh tools.
func (a *Assistant) emContext() string {
	if a.em == nil || !a.em.available() {
		return ""
	}
	var sb strings.Builder
	sb.WriteString("\n\n【东方财富实盘持仓（用户真实账户 · 主账户 · 客户端 OCR 只读缓存 + 实时行情）】\n")
	if b := a.em.Current(); b.UpdatedAt.IsZero() {
		sb.WriteString("暂无缓存数据，可用 refresh_em_positions 读取。\n")
	} else {
		sb.WriteString(b.Summary())
		sb.WriteString("\n")
	}
	sb.WriteString("用户问「持仓 / 账户 / 仓位 / 赚了多少 / 浮盈」时默认指这个实盘账户，请优先使用本段数据或 get_em_positions / refresh_em_positions；只有用户明确说「纸面 / 模拟 / 影子」时才引用纸面策略账本。实盘口径：回到成本价（含费保本）附近减亏了结、不割肉，不套用纸面 -5% 止损。不要编造数字，不要与纸面账本混在一起；回答里不要主动提纸面策略/影子账号（除非用户明确问「纸面/影子」）。\n")
	sb.WriteString(a.tPromptBlock())
	return sb.String()
}

// emOverviewLine is the compact real-position line shown in the expanded UI.
func (t *emTracker) OverviewLine() string {
	if t == nil || !t.available() {
		return ""
	}
	b := t.Current()
	if b.UpdatedAt.IsZero() {
		return "实盘持仓：尚未更新"
	}
	line := "实盘 " + b.UpdatedAt.Format("01-02 15:04") + fmt.Sprintf("｜市值 %.0f", b.MarketValue)
	parts := make([]string, 0, len(b.Positions))
	for _, p := range b.Positions {
		parts = append(parts, fmt.Sprintf("%s %+.1f%%", p.Code, p.PnLPct))
	}
	if len(parts) > 0 {
		line += "｜" + strings.Join(parts, " ")
	}
	if !t.cfg.enabled() {
		line += "（监控关）"
	}
	return line
}

// emMonitorLoop polls quotes every 30s and refreshes positions on schedule.
func (a *assistantApp) emMonitorLoop() {
	ticker := time.NewTicker(30 * time.Second)
	defer ticker.Stop()
	a.emMonitorTick(time.Now(), true)
	for now := range ticker.C {
		a.emMonitorTick(now, false)
	}
}

func (a *assistantApp) emMonitorTick(now time.Time, first bool) {
	if a.assistant == nil || a.assistant.em == nil {
		return
	}
	t := a.assistant.em
	if !t.available() || !t.cfg.enabled() {
		return
	}
	var events []ProactiveEvent
	events = append(events, t.CheckQuotes(now, inTradingSession(now))...)
	if t.dueForRefresh(now, first) {
		if _, rev, err := t.Refresh(); err == nil {
			events = append(events, rev...)
		} else {
			t.noteRefreshErr(err)
		}
	}
	t.ensureDBSynced(now)
	events = append(events, t.failureEvents(now)...)
	if len(events) > 0 {
		a.proactive.emit(a, events)
	}
	if a.win != nil {
		a.win.Update(func() { a.win.Invalidate() })
	}
}

// emRefreshManual is triggered from the context menu.
func (a *assistantApp) emRefreshManual() {
	if a.assistant == nil || a.assistant.em == nil || !a.assistant.em.available() {
		return
	}
	a.win.Update(func() {
		a.setBubble("正在读取东方财富持仓…")
		a.win.Invalidate()
	})
	ans := a.assistant.emRefreshReply()
	a.assistant.mem.remember("（菜单）更新东方财富持仓", ans)
	a.win.Update(func() {
		lines := strings.Split(ans, "\n")
		a.setBubble(lines[0])
		for _, line := range lines {
			a.chat = append(a.chat, "小助理: "+line)
		}
		if len(a.chat) > 40 {
			a.chat = a.chat[len(a.chat)-40:]
		}
		a.win.Invalidate()
	})
}
