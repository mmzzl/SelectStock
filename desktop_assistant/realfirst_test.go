package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func sampleRealBook() EMPositionBook {
	now := time.Now()
	return EMPositionBook{
		UpdatedAt:   now,
		LiveAt:      now,
		TotalAssets: 20639.85,
		MarketValue: 20569.5,
		Cash:        70.35,
		TotalPnL:    -6045.68,
		DayPnL:      -317.8,
		Positions: []EMPosition{
			{Code: "588780", Name: "科创芯片设", Qty: 21700, Cost: 0.756, Price: 0.675, PnL: -1757.7, PnLPct: -10.71, DayPnL: -250, MarketValue: 14647.5},
			{Code: "002187", Name: "广百股份", Qty: 1400, Cost: 7.294, Price: 4.52, PnL: -3883.6, PnLPct: -38.03, DayPnL: -67.8, MarketValue: 6328},
		},
	}
}

func assistantWithRealBook(b EMPositionBook) *Assistant {
	tr := &emTracker{book: b, hasBook: true, live: b, hasLive: true}
	return &Assistant{em: tr}
}

func TestRealAccountIsPrimaryInBubbleOverviewAndBriefings(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	book := sampleRealBook()
	a := assistantWithRealBook(book)
	s := sampleSnapshot()

	if got := a.realBubbleLine(); !strings.Contains(got, "实盘") || !strings.Contains(got, "588780") || !strings.Contains(got, "002187") {
		t.Fatalf("bubble should show real assets: %q", got)
	}
	if strings.Contains(a.realBubbleLine(), "002414") {
		t.Fatalf("bubble leaked paper holding: %q", a.realBubbleLine())
	}
	ov := strings.Join(a.realOverviewLines(), "\n")
	for _, want := range []string{"东方财富", "总资产 ¥20639.85", "588780", "002187", "成本 0.756"} {
		if !strings.Contains(ov, want) {
			t.Fatalf("overview missing %q:\n%s", want, ov)
		}
	}
	if strings.Contains(ov, "002414") {
		t.Fatalf("overview leaked paper holding:\n%s", ov)
	}
	if pl := a.paperLine(&s); !strings.Contains(pl, "纸面策略") || !strings.Contains(pl, "002414") {
		t.Fatalf("paper line must be labelled and show paper holding: %q", pl)
	}

	// Daily briefings describe real holdings and label paper items.
	mem := loadMemory()
	wed := time.Date(2026, 12, 30, 8, 55, 0, 0, time.Local)
	evs := (dailyScheduler{}).dueWithBook(wed, &s, builtinRuleDigest(), mem, book)
	if len(evs) != 1 {
		t.Fatalf("expected premarket briefing, got %+v", evs)
	}
	body := evs[0].Body
	for _, want := range []string{"实盘", "588780", "002187", "回本价"} {
		if !strings.Contains(body, want) {
			t.Fatalf("real briefing missing %q: %s", want, body)
		}
	}
	// Briefings must stay pure real-account: no shadow/paper holdings or orders.
	for _, bad := range []string{"纸面", "影子", "002414", "000620"} {
		if strings.Contains(body, bad) {
			t.Fatalf("real briefing leaked paper content %q: %s", bad, body)
		}
	}
}

func TestRealAccountAnswersPlainHoldingQuestions(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	book := sampleRealBook()
	mcp := newMCPManager(map[string]MCPServerConfig{"em": {Command: "/bin/true"}})
	tr := newEMTracker(Config{}, mcp)
	tr.book, tr.hasBook, tr.live, tr.hasLive = book, true, book, true
	a := &Assistant{em: tr}
	s := sampleSnapshot()

	ans := a.localReply("现在持仓怎么样", &s)
	for _, want := range []string{"实盘", "588780", "002187"} {
		if !strings.Contains(ans, want) {
			t.Fatalf("local reply missing %q:\n%s", want, ans)
		}
	}
	for _, bad := range []string{"纸面", "影子", "002414"} {
		if strings.Contains(ans, bad) {
			t.Fatalf("plain holding reply leaked paper content %q:\n%s", bad, ans)
		}
	}
	// Explicit paper question still shows the shadow account details.
	paper := a.localReply("纸面账本持仓怎么样", &s)
	if !strings.Contains(paper, "002414") || strings.Contains(paper, "588780") {
		t.Fatalf("paper question should show paper book: %s", paper)
	}
}

func TestEMBreakevenAlerts(t *testing.T) {
	book := EMPositionBook{
		UpdatedAt: time.Now(),
		Positions: []EMPosition{{Code: "588780", Name: "科创芯片设", Qty: 1000, Cost: 0.70}},
	}
	st := &emAlertBuckets{}
	allow := func(string, time.Duration) bool { return true }
	now := time.Date(2026, 12, 29, 10, 30, 0, 0, time.Local)

	quote := func(price float64) []ProactiveEvent {
		return emQuoteAlerts(book, map[string]Quote{"588780": {Code: "588780", Price: price}}, now, st, 3, 5, allow)
	}
	quote(0.63) // baseline -10%
	evs := quote(0.692)
	if !hasPrefix(evs, "em:nearbe:588780") {
		t.Fatalf("expected near-breakeven alert, got %+v", evs)
	}
	evs = quote(0.71)
	if !hasPrefix(evs, "em:breakeven:588780") {
		t.Fatalf("expected breakeven-reached alert, got %+v", evs)
	}
}

func TestPaperAlertsAreLabelled(t *testing.T) {
	p := newProactiveState()
	rules := builtinRuleDigest()
	base := sampleSnapshot()
	p.detect(&base, rules)
	hit := base
	hit.Quote.Price = 9.60
	evs := p.detect(&hit, rules)
	for _, ev := range evs {
		if strings.HasPrefix(ev.Key, "stop:") && !strings.Contains(ev.Title, "纸面策略") {
			t.Fatalf("paper alert must be labelled 纸面策略: %+v", ev)
		}
	}
}

func TestBuildAdviceUsesRealHoldings(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.URL.Path, "/api/v1/sector/kline") {
			http.NotFound(w, r)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"success": true, "code": 0, "message": "ok",
			"data": map[string]any{
				"code": "588780", "name": "科创芯片设计ETF",
				"bars": makeTrendBars(60),
			},
		})
	}))
	defer srv.Close()
	a := newAssistant(Config{APIBase: srv.URL, Token: "t"})
	book := sampleRealBook()
	a.em = &emTracker{book: book, hasBook: true, live: book, hasLive: true}
	s := sampleSnapshot()

	out := a.BuildAdvice(&s, "")
	for _, want := range []string{"实盘持仓专业分析", "588780", "东方财富实盘", "回本价", "不割肉", "不构成投资建议"} {
		if !strings.Contains(out, want) {
			t.Fatalf("real advice missing %q:\n%s", want, out)
		}
	}
	if strings.Contains(out, "002414") || strings.Contains(out, "止损价") {
		t.Fatalf("real advice leaked paper rules/holding:\n%s", out)
	}
}

// Paper-book proactive events must be classified so they can be suppressed
// once a real-account snapshot exists.
func TestPaperBookEventClassification(t *testing.T) {
	paper := []string{"order:2026-12-30", "ledger:2026-12-29", "stop:hit:002414:2026-12-29",
		"stop:near:002414:2026-12-29", "breakeven:002414:2026-12-29", "expiry:002414:2026-12-29"}
	real := []string{"em:nearbe:588780:2026-12-29", "t:sell:588780:20261229:0", "daily:2026-12-29|close", "msg:x"}
	for _, k := range paper {
		if !paperBookEvent(k) {
			t.Fatalf("expected paper event: %s", k)
		}
	}
	for _, k := range real {
		if paperBookEvent(k) {
			t.Fatalf("real event misclassified as paper: %s", k)
		}
	}
}

// Remote/Windows clients have no EastMoney MCP bridge: they must pull the
// host OCR snapshot from the API so they still show the real account.
func TestRemoteClientPullsRealBookFromAPI(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/paper-book/real-account" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"success":true,"code":0,"message":"ok","data":{
			"updated_at":"2026-12-29T16:33:10+08:00",
			"total_assets":20892.55,"market_value":20822.2,"cash":70.35,
			"total_pnl":-5794.6,"day_pnl":0,
			"positions":[
				{"code":"588780","name":"科创芯片设","qty":21700,"avail":21700,"cost":0.756,"price":0.666,"pnl":-1953,"pnl_pct":-11.9,"market_value":14452.2},
				{"code":"002187","name":"广百股份","qty":1400,"avail":1400,"cost":7.294,"price":4.55,"pnl":-3841.6,"pnl_pct":-37.62,"market_value":6370}
			]}}`))
	}))
	defer srv.Close()
	client := &apiClient{cfg: Config{APIBase: srv.URL, Token: "tok"}, http: srv.Client()}
	tr := newEMTracker(Config{}, nil)
	tr.client = client
	if tr.configured() {
		t.Fatal("remote tracker must not pretend to have local em MCP")
	}
	if !tr.available() || !tr.remote() {
		t.Fatal("remote tracker should be available through API")
	}
	_, _, err := tr.Refresh()
	if err != nil {
		t.Fatalf("remote refresh: %v", err)
	}
	b := tr.Current()
	if len(b.Positions) != 2 || b.Positions[0].Code != "588780" || b.Positions[1].Code != "002187" {
		t.Fatalf("remote book not populated: %+v", b)
	}
	if b.UpdatedAt.IsZero() || b.Cash != 70.35 {
		t.Fatalf("remote book fields missing: %+v", b)
	}
	a := &Assistant{em: tr}
	if got := a.realBubbleLine(); !strings.Contains(got, "实盘") || !strings.Contains(got, "588780") || strings.Contains(got, "002414") {
		t.Fatalf("remote bubble should show real account: %q", got)
	}
	if got := strings.Join(a.realOverviewLines(), "\n"); strings.Contains(got, "002414") || !strings.Contains(got, "东方财富") {
		t.Fatalf("remote overview should be real-only:\n%s", got)
	}
}
