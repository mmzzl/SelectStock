package main

import (
	"math"
	"strings"
	"testing"
	"time"
)

const emPositionsSample = `窗口：「东方财富证券交易」 1856x1046 @(-3,-1)
持仓页截图：/home/home/.config/eastmoney-mcp/shots/em-20261228-220752.199.png

【Python OCR 文字】（RapidOCR，行首 [x,y] 为图片像素坐标）
[254,471] 资金持仓
[342,471] 当日委托
[428,470] 当日成交
[1708,476] 隐藏资金信息
[278,516] 总资产20639.85
[470,516] 证券市值20569.50
[657,516] 可用资金70.35
[855,515] 可取资金70.35
[1062,515] 持仓盈亏-6045.68
[1269,516] 当日参考盈亏-317.80
[285,550] 证券代码
[366,550] 证券名称
[445,550] 持仓数量
[525,550] 可用数量
[605,550] 成本价
[685,550] 最新价
[781,550] 持仓盈亏比例！
[874,550] 持仓盈亏
[970,550] 当日盈亏比例
[1065,550] 当日盈亏
[1134,550] 买入均价
[1225,549] 个股仓位
[1305,549] 最新市值
[1385,550] 交易市场
[1465,549] 股东账号
[1546,550] 而种
[273,573] 588780
[366,573] 科创芯片设.
[463,573] 21700
[543,573] 21700
[625,572] 0.756
[705,572] 0.655
[803,573] -13.360%
[885,573] -2190.68
[998,571] -2.093%
[1079,573] -303.80
[1165,572] 0.755
[1239,573] 68.86%
[1311,573] 14213.500
[1374,572] 沪市A股
[1464,573] A613988401
[1530,573] 人民币
[273,598] 002187
[356,598] 广百股份
[466,598] 1400
[625,598] 7.294
[705,598] 4.540
[803,598] -37.757%
[885,598] -3855.00
[998,597] -0.220%
[1082,598] -14.00
[1165,598] 7.294
[1239,598] 30.79%
[1314,598] 6356.000
[1374,597] 深市A股
[1465,598] 0275842917
[1530,598] 人民币
[229,1029] -4.07
[326,1029] -0.11%
[435,1029] 深证成指
[537,1030] 10274.88
[636,1029] -35.17
[729,1029] -0.34%
[838,1029] 创业板指
[936,1029] 2194.40
[1037,1029] +5.07
[1134,1029] +0.23%
[1240,1029] 中小100
[1339,1029] 6513.67
[1442,1029] -50.29
[1534,1029] -0.77%
`

func TestParseEMPositions(t *testing.T) {
	b, err := parseEMPositions(emPositionsSample)
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	if b.TotalAssets != 20639.85 || b.MarketValue != 20569.50 || b.Cash != 70.35 || b.TotalPnL != -6045.68 || b.DayPnL != -317.80 {
		t.Fatalf("summary mismatch: %+v", b)
	}
	if b.Shot == "" || !strings.HasSuffix(b.Shot, "em-20261228-220752.199.png") {
		t.Fatalf("shot path missing: %q", b.Shot)
	}
	if len(b.Positions) != 2 {
		t.Fatalf("want 2 positions, got %d: %+v", len(b.Positions), b.Positions)
	}
	p := b.Positions[0]
	if p.Code != "588780" || p.Name != "科创芯片设" || p.Qty != 21700 || p.Avail != 21700 ||
		p.Cost != 0.756 || p.Price != 0.655 || p.PnLPct != -13.360 || p.PnL != -2190.68 ||
		p.DayPnL != -303.80 || p.MarketValue != 14213.50 || p.Market != "沪市A股" {
		t.Fatalf("row0 mismatch: %+v", p)
	}
	// 可用数量 cell is blank for T+1 locked shares; column matching by x must
	// leave Avail=0 instead of shifting subsequent numbers.
	q := b.Positions[1]
	if q.Code != "002187" || q.Name != "广百股份" || q.Qty != 1400 || q.Avail != 0 ||
		q.Cost != 7.294 || q.Price != 4.540 || q.PnLPct != -37.757 || q.PnL != -3855.00 ||
		q.DayPnL != -14.00 || q.MarketValue != 6356.00 || q.Market != "深市A股" {
		t.Fatalf("row1 mismatch: %+v", q)
	}
}

func TestParseEMPositionsErrors(t *testing.T) {
	if _, err := parseEMPositions("没有 OCR 行"); err == nil {
		t.Fatal("expected error without OCR lines")
	}
	if _, err := parseEMPositions("[100,50] 证券代码\n[200,50] 持仓数量\n"); err == nil {
		t.Fatal("expected error without header price column")
	}
}

func TestEMBookSummaryAndOverlay(t *testing.T) {
	b, err := parseEMPositions(emPositionsSample)
	if err != nil {
		t.Fatal(err)
	}
	b.UpdatedAt = time.Date(2026, 12, 28, 22, 7, 52, 0, time.Local)
	summary := b.Summary()
	for _, want := range []string{"东方财富实盘持仓", "20639.85", "588780", "科创芯片设", "21700", "002187", "广百股份", "1400", "-37.76"} {
		if !strings.Contains(summary, want) {
			t.Fatalf("summary missing %q:\n%s", want, summary)
		}
	}

	// Overlay live quotes: 002187 rises to 4.80 (+5.73% vs prev close 4.54).
	now := time.Date(2026, 12, 29, 10, 0, 0, 0, time.Local)
	live := b.withQuotes(map[string]Quote{
		"002187": {Code: "002187", Price: 4.80, PrevClose: 4.54, ChangePct: 5.73},
	}, now)
	q := live.Positions[1]
	if q.Price != 4.80 || math.Abs(q.PnLPct-((4.80/7.294-1)*100)) > 1e-9 || q.DayPnL != 364 {
		t.Fatalf("overlay row mismatch: %+v", q)
	}
	if live.MarketValue != round2(14213.50+4.80*1400) || live.TotalAssets != round2(live.Cash+live.MarketValue) {
		t.Fatalf("overlay totals mismatch: %+v", live)
	}
	if live.LiveAt != now || !strings.Contains(live.Summary(), "实时价 10:00:00") {
		t.Fatalf("live stamp missing: %s", live.Summary())
	}
}

func TestEMQuoteAlerts(t *testing.T) {
	now := time.Date(2026, 12, 29, 10, 0, 0, 0, time.Local)
	book := EMPositionBook{Positions: []EMPosition{
		{Code: "002187", Name: "广百股份", Qty: 1400, Cost: 7.294, Price: 4.54},
	}}
	st := &emAlertBuckets{}
	allowAll := func(string, time.Duration) bool { return true }

	// Baseline: no alerts on first observation.
	qs := map[string]Quote{"002187": {Code: "002187", Price: 4.60, PrevClose: 4.54, ChangePct: 1.32}}
	if evs := emQuoteAlerts(book, qs, now, st, 3, 5, allowAll); len(evs) != 0 {
		t.Fatalf("baseline should be silent: %+v", evs)
	}
	// Intraday move crosses +3% and PnL bucket changes (-37% → -34.9% still
	// within same 5pp bucket? floor(-37.0/5)=-8, floor(-34.9/5)=-7 → changes).
	qs["002187"] = Quote{Code: "002187", Price: 4.76, PrevClose: 4.54, ChangePct: 4.85}
	evs := emQuoteAlerts(book, qs, now, st, 3, 5, allowAll)
	if len(evs) != 2 {
		t.Fatalf("want move + pnl alert, got %+v", evs)
	}
	if evs[0].Level != "info" || !strings.Contains(evs[0].Title, "日内大涨") || !strings.Contains(evs[0].Title, "+4.85%") {
		t.Fatalf("unexpected move alert: %+v", evs[0])
	}
	if !strings.Contains(evs[1].Title, "亏损收窄") {
		t.Fatalf("unexpected pnl alert: %+v", evs[1])
	}
	// Same quotes again: dedup / no bucket change → silent.
	if evs := emQuoteAlerts(book, qs, now, st, 3, 5, allowAll); len(evs) != 0 {
		t.Fatalf("repeat should be silent: %+v", evs)
	}
	// Sharp drop below -3% and deeper loss bucket.
	qs["002187"] = Quote{Code: "002187", Price: 4.30, PrevClose: 4.54, ChangePct: -5.29}
	evs = emQuoteAlerts(book, qs, now, st, 3, 5, allowAll)
	if len(evs) != 2 || evs[0].Level != "warn" || !strings.Contains(evs[0].Title, "日内大跌") || !strings.Contains(evs[1].Title, "浮亏扩大") {
		t.Fatalf("unexpected drop alerts: %+v", evs)
	}
	// Deny via allow → suppressed even when bucket changes again.
	qs["002187"] = Quote{Code: "002187", Price: 4.00, PrevClose: 4.54, ChangePct: -11.9}
	deny := func(string, time.Duration) bool { return false }
	if evs := emQuoteAlerts(book, qs, now, st, 3, 5, deny); len(evs) != 0 {
		t.Fatalf("deny should suppress: %+v", evs)
	}
}

func TestDiffEMBooks(t *testing.T) {
	old := EMPositionBook{Positions: []EMPosition{
		{Code: "588780", Name: "科创芯片设", Qty: 21700},
		{Code: "002187", Name: "广百股份", Qty: 1400},
	}}
	next := EMPositionBook{Positions: []EMPosition{
		{Code: "002187", Name: "广百股份", Qty: 2800, Avail: 1400, Cost: 7.294, Price: 4.54},
		{Code: "600000", Name: "浦发银行", Qty: 1000, Cost: 10, Price: 10},
	}}
	evs := diffEMBooks(old, next)
	if len(evs) != 3 {
		t.Fatalf("want 3 change events, got %+v", evs)
	}
	joined := ""
	for _, e := range evs {
		joined += e.Title + "|" + e.Body + "\n"
	}
	for _, want := range []string{"实盘持仓变动：002187", "1400 → 2800", "实盘新增持仓：600000", "实盘持仓已清空：588780"} {
		if !strings.Contains(joined, want) {
			t.Fatalf("missing %q in:\n%s", want, joined)
		}
	}
	if evs := diffEMBooks(old, old); len(evs) != 0 {
		t.Fatalf("identical books should produce no diff: %+v", evs)
	}
}

func TestInTradingSession(t *testing.T) {
	loc := time.Local
	yes := []time.Time{
		time.Date(2026, 12, 28, 9, 15, 0, 0, loc),  // Monday open auction
		time.Date(2026, 12, 28, 10, 30, 0, 0, loc), // Monday morning
		time.Date(2026, 12, 28, 14, 59, 0, 0, loc), // Monday close
	}
	no := []time.Time{
		time.Date(2026, 12, 28, 9, 0, 0, 0, loc),
		time.Date(2026, 12, 28, 12, 0, 0, 0, loc),
		time.Date(2026, 12, 28, 15, 30, 0, 0, loc),
		time.Date(2026, 12, 26, 10, 30, 0, 0, loc), // Saturday
	}
	for _, tm := range yes {
		if !inTradingSession(tm) {
			t.Errorf("%s should be trading", tm)
		}
	}
	for _, tm := range no {
		if inTradingSession(tm) {
			t.Errorf("%s should not be trading", tm)
		}
	}
}

func TestEMTrackerScheduleAndStatus(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	tr := &emTracker{cfg: EMMonitorConfig{}, seen: map[string]time.Time{}}
	// No book yet → refresh immediately.
	now := time.Date(2026, 12, 29, 10, 0, 0, 0, time.Local)
	if !tr.dueForRefresh(now, false) {
		t.Fatal("empty tracker must refresh")
	}
	tr.book = EMPositionBook{UpdatedAt: now.Add(-6 * time.Minute)}
	tr.hasBook = true
	// Trading hours: 5 min interval → due after 6 min.
	if !tr.dueForRefresh(now, false) {
		t.Fatal("6min old book should be due during trading")
	}
	tr.book.UpdatedAt = now.Add(-2 * time.Minute)
	if tr.dueForRefresh(now, false) {
		t.Fatal("2min old book should not be due")
	}
	// First tick refreshes stale (>5min) data even off-hours; afterwards 30min.
	off := time.Date(2026, 12, 29, 21, 0, 0, 0, time.Local)
	tr.book.UpdatedAt = off.Add(-6 * time.Minute)
	tr.lastAttempt = time.Time{}
	if !tr.dueForRefresh(off, true) {
		t.Fatal("first tick should refresh stale book")
	}
	tr.book.UpdatedAt = off.Add(-10 * time.Minute)
	if tr.dueForRefresh(off, false) {
		t.Fatal("off-hours 10min old book should not be due")
	}
	tr.book.UpdatedAt = off.Add(-31 * time.Minute)
	if !tr.dueForRefresh(off, false) {
		t.Fatal("off-hours 31min old book should be due")
	}
	// Retry throttle: failing refresh within 5 min is not retried.
	tr.lastAttempt = off.Add(-1 * time.Minute)
	if tr.dueForRefresh(off, false) {
		t.Fatal("recent attempt should throttle retries")
	}
	if s := tr.FormatMonitorStatus(); !strings.Contains(s, "已开启") || !strings.Contains(s, "±3%") || !strings.Contains(s, "每 5 分钟") {
		t.Fatalf("unexpected status: %s", s)
	}
	offFlag := false
	tr.cfg.Enabled = &offFlag
	if s := tr.FormatMonitorStatus(); !strings.Contains(s, "已关闭") {
		t.Fatalf("expected closed status: %s", s)
	}
}

func TestEMCommandRouting(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	mcp := newMCPManager(map[string]MCPServerConfig{"em": {Command: "/bin/true"}})
	tr := newEMTracker(Config{}, mcp)
	tr.book, tr.hasBook, tr.live, tr.hasLive = EMPositionBook{
		UpdatedAt:   time.Now(),
		Positions:   []EMPosition{{Code: "002187", Name: "广百股份", Qty: 1400, Cost: 7.294, Price: 4.54, PnLPct: -37.757}},
		TotalAssets: 20639.85, MarketValue: 20568, Cash: 70.35,
	}, true, EMPositionBook{}, false

	a := &Assistant{em: tr}
	// Cached EastMoney query.
	if ans, ok := a.tryEMCommand("东方财富持仓现在怎么样"); !ok || !strings.Contains(ans, "002187") || !strings.Contains(ans, "广百股份") {
		t.Fatalf("em query failed: ok=%v ans=%s", ok, ans)
	}
	// Monitor status query.
	if ans, ok := a.tryEMCommand("持仓监控状态"); !ok || !strings.Contains(ans, "东方财富实盘持仓监控") || !strings.Contains(ans, "每 5 分钟") {
		t.Fatalf("monitor query failed: ok=%v ans=%s", ok, ans)
	}
	// Plain account questions now default to the real brokerage account.
	for _, q := range []string{"现在持仓怎么样", "我赚了多少", "账户还有多少钱"} {
		if ans, ok := a.tryEMCommand(q); !ok || !strings.Contains(ans, "002187") {
			t.Fatalf("query %q should route to real account: ok=%v ans=%s", q, ok, ans)
		}
	}
	// Paper-book questions and strategy topics must not be hijacked.
	for _, q := range []string{"纸面策略持仓怎么样", "影子账号赚了多少", "明天买什么", "止损规则是什么", "最近成交"} {
		if ans, ok := a.tryEMCommand(q); ok {
			t.Fatalf("query %q should not route to EM: %s", q, ans)
		}
	}
}
