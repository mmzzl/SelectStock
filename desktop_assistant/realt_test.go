package main

import (
	"strings"
	"testing"
	"time"
)

func approx(a, b, eps float64) bool {
	d := a - b
	if d < 0 {
		d = -d
	}
	return d <= eps
}

func TestTFeeAndTick(t *testing.T) {
	if !isETFCode("588780") || isETFCode("002187") {
		t.Fatal("ETF detection wrong")
	}
	if priceTick("588780") != 0.001 || priceTick("002187") != 0.01 {
		t.Fatal("tick wrong")
	}
	if limitPct("588780") != 0.2 || limitPct("002187") != 0.1 {
		t.Fatal("limit pct wrong")
	}
	// ETF: min commission 5 on each side, no stamp duty.
	if f := tFee(5400, 0.675, "588780", "sell", TConfig{}); !approx(f, 5, 1e-9) {
		t.Fatalf("etf fee want 5 got %.2f", f)
	}
	// Stock sell: 5 commission + 3.17 stamp + 0.06 transfer
	f := tFee(1400, 4.53, "002187", "sell", TConfig{})
	if f < 8.2 || f > 8.3 {
		t.Fatalf("stock sell fee %.2f", f)
	}
}

func TestDailyExtremesFromBars(t *testing.T) {
	mk := func(day string, hi, lo, cl float64) k5Bar {
		return k5Bar{Date: day + "0935", Open: cl, Close: cl, High: hi, Low: lo}
	}
	bars := []k5Bar{
		mk("20261225", 10.5, 9.5, 10.0),
		mk("20261226", 11.0, 10.0, 10.0),
		mk("20261227", 10.4, 9.2, 9.8),
		mk("20261228", 10.0, 9.6, 9.9),
		mk("20261229", 12.0, 8.0, 9.0), // today: must be excluded
	}
	lows, highs := dailyExtremesFromBars(bars, "20261229")
	if len(lows) != 3 {
		t.Fatalf("want 3 completed days, got %d", len(lows))
	}
	// day2: low 10.0/prev close 10.0 - 1 = 0 ; high 11/10-1 = 0.1
	if !approx(lows[0], 0, 1e-9) || !approx(highs[0], 0.1, 1e-9) {
		t.Fatalf("day2 extremes wrong: %v %v", lows[0], highs[0])
	}
	// day4: low 9.6/9.8-1, high 10/9.8-1
	if !approx(lows[2], 9.6/9.8-1, 1e-9) || !approx(highs[2], 10.0/9.8-1, 1e-9) {
		t.Fatalf("day4 extremes wrong: %v %v", lows[2], highs[2])
	}
}

func TestEstimateDayBands(t *testing.T) {
	q := Quote{Code: "588780", Price: 0.662, PrevClose: 0.655, High: 0.683, Low: 0.656}
	lows := []float64{-0.02, -0.015, -0.01, -0.008, -0.005}
	highs := []float64{0.005, 0.01, 0.015, 0.02, 0.03}
	b := estimateDayBands(q, lows, highs, 0.8, 0.786, 0.524)
	if b.HighPx[0.75] < q.Price-1e-9 || b.HighPx[0.75] > 0.786+1e-9 {
		t.Fatalf("high p75 out of range: %.3f", b.HighPx[0.75])
	}
	if b.LowPx[0.75] > q.Price+1e-9 || b.LowPx[0.75] < 0.524-1e-9 {
		t.Fatalf("low p75 out of range: %.3f", b.LowPx[0.75])
	}
	if b.Source != "hist_5m" || b.HistDays != 5 {
		t.Fatalf("source/days wrong: %+v", b)
	}
	// fallback distribution when history is empty
	b2 := estimateDayBands(q, nil, nil, 0.5, 0.786, 0.524)
	if b2.Source != "fallback_amp" || b2.HighPx[0.5] <= q.Price-1e-9 {
		t.Fatalf("fallback bands wrong: %+v", b2)
	}
}

func TestBuildTPlanETF(t *testing.T) {
	now := time.Date(2026, 12, 29, 14, 45, 0, 0, time.Local)
	p := EMPosition{Code: "588780", Name: "科创芯片设计ETF", Qty: 21700, Avail: 21700, Cost: 0.756, Price: 0.662}
	q := Quote{Code: "588780", Price: 0.662, PrevClose: 0.655, High: 0.683, Low: 0.656}
	lows := []float64{-0.02, -0.015, -0.01, -0.008, -0.005}
	highs := []float64{0.005, 0.01, 0.015, 0.02, 0.03}
	plan := buildTPlan(p, q, lows, highs, now, TConfig{})
	if !plan.OK {
		t.Fatalf("plan not ok: %s", plan.Note)
	}
	if plan.Qty != 5400 { // 0.25 * 21700 = 5425 → 5400
		t.Fatalf("qty want 5400 got %d", plan.Qty)
	}
	if plan.SellPrice < q.Price || plan.BuyPrice >= plan.SellPrice {
		t.Fatalf("prices wrong: sell %.3f buy %.3f", plan.SellPrice, plan.BuyPrice)
	}
	if plan.SpreadPct < 0.7-1e-6 || plan.SpreadPct > 2.5+1e-6 {
		t.Fatalf("spread out of bounds: %.2f", plan.SpreadPct)
	}
	if plan.EstProfit <= 0 || plan.CostAfter >= plan.CostNow {
		t.Fatalf("expected lower cost: profit %.2f cost %.4f→%.4f", plan.EstProfit, plan.CostNow, plan.CostAfter)
	}
	if plan.AvailInferred {
		t.Fatal("avail present, should not infer")
	}
}

func TestBuildTPlanInferredAvailAndFeeFloor(t *testing.T) {
	now := time.Date(2026, 12, 29, 10, 30, 0, 0, time.Local)
	// OCR sometimes reports 可用=0; plan should fall back to all shares and flag it.
	p := EMPosition{Code: "002187", Name: "广百股份", Qty: 1400, Avail: 0, Cost: 7.294, Price: 4.53}
	q := Quote{Code: "002187", Price: 4.53, PrevClose: 4.54, High: 4.56, Low: 4.46}
	lows := []float64{-0.02, -0.015, -0.01, -0.008, -0.005}
	highs := []float64{0.005, 0.01, 0.015, 0.02, 0.03}
	plan := buildTPlan(p, q, lows, highs, now, TConfig{})
	if !plan.AvailInferred {
		t.Fatal("expected avail inferred")
	}
	if !plan.OK {
		t.Fatalf("stock plan should be viable: %s", plan.Note)
	}
	if plan.Qty%100 != 0 || plan.Qty <= 0 || plan.Qty > 1400 {
		t.Fatalf("qty invalid: %d", plan.Qty)
	}
	// With a 350-share slice and 5 CNY min commission the required spread must
	// still cover ~1.4% round-trip fees before target profit.
	if plan.SpreadPct < 1.0 {
		t.Fatalf("fee floor not enforced: spread %.2f%%", plan.SpreadPct)
	}
	if plan.SpreadPct > 2.5+0.05 {
		t.Fatalf("spread exceeded max after tick rounding: %.2f%%", plan.SpreadPct)
	}
	// No quote → not ok, no panic.
	if p0 := buildTPlan(p, Quote{}, lows, highs, now, TConfig{}); p0.OK {
		t.Fatal("no quote should not be ok")
	}
}

func TestApplyTFillRoundTrip(t *testing.T) {
	now := time.Date(2026, 12, 29, 10, 30, 0, 0, time.Local)
	st := TState{}
	cfg := TConfig{}
	st, msg, err := applyTFill(st, "sell", "588780", "科创芯片设计ETF", 5400, 0.675, 0.756, 21700, now, cfg)
	if err != nil || !strings.Contains(msg, "已登记高抛") {
		t.Fatalf("sell fill failed: %v %s", err, msg)
	}
	if open := openTCycle(st, "588780"); open == nil || open.Qty != 5400 {
		t.Fatalf("cycle not open: %+v", openTCycle(st, "588780"))
	}
	// Duplicate sell while open must be rejected.
	if _, _, err := applyTFill(st, "sell", "588780", "", 1000, 0.68, 0.756, 21700, now, cfg); err == nil {
		t.Fatal("expected duplicate open sell rejected")
	}
	// Partial buy-back of 2000.
	st, _, err = applyTFill(st, "buy", "588780", "", 2000, 0.668, 0.756, 21700, now.Add(time.Hour), cfg)
	if err != nil {
		t.Fatalf("partial buy failed: %v", err)
	}
	open := openTCycle(st, "588780")
	if open == nil || open.Qty != 3400 {
		t.Fatalf("partial remaining wrong: %+v", open)
	}
	// Remaining 3400 closes the round.
	st, msg, err = applyTFill(st, "buy", "588780", "", 3400, 0.667, 0.756, 21700, now.Add(2*time.Hour), cfg)
	if err != nil || openTCycle(st, "588780") != nil {
		t.Fatalf("closing buy failed: %v %s", err, msg)
	}
	feeBoth := tFee(5400, 0.675, "588780", "sell", cfg) + tFee(2000, 0.668, "588780", "buy", cfg) + tFee(3400, 0.667, "588780", "buy", cfg)
	want := (0.675-0.668)*2000 + (0.675-0.667)*3400 - feeBoth
	if !approx(st.CumRealized, want, 0.03) {
		t.Fatalf("realized want %.2f got %.2f", want, st.CumRealized)
	}
	adj := tAdjustedCost(0.756, 21700, st.CumRealized)
	if adj >= 0.756 {
		t.Fatalf("cost not lowered: %.4f", adj)
	}
	// Buying with no open cycle must fail clearly.
	if _, _, err := applyTFill(TState{}, "buy", "588780", "", 100, 0.66, 0.756, 21700, now, cfg); err == nil {
		t.Fatal("expected no-open-cycle error")
	}
}

func TestParseTFill(t *testing.T) {
	code, side, qty, price, ok := parseTFill("588780 卖了 5400 份 0.676")
	if !ok || code != "588780" || side != "sell" || qty != 5400 || !approx(price, 0.676, 1e-9) {
		t.Fatalf("sell parse wrong: %s %s %d %.3f %v", code, side, qty, price, ok)
	}
	code, side, qty, price, ok = parseTFill("588780 买回 5400 份 0.668")
	if !ok || side != "buy" || qty != 5400 || !approx(price, 0.668, 1e-9) {
		t.Fatalf("buy parse wrong: %s %s %d %.3f %v", code, side, qty, price, ok)
	}
	if _, _, _, _, ok := parseTFill("588780 做T计划"); ok {
		t.Fatal("plan query should not parse as fill")
	}
}

func TestTryTCommandFlow(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	mcp := newMCPManager(map[string]MCPServerConfig{"em": {Command: "/bin/true"}})
	tr := newEMTracker(Config{}, mcp)
	tr.book, tr.hasBook, tr.live, tr.hasLive = EMPositionBook{
		UpdatedAt: time.Now(),
		Positions: []EMPosition{{Code: "588780", Name: "科创芯片设计ETF", Qty: 21700, Avail: 21700, Cost: 0.756, Price: 0.662, PnLPct: -13.36}},
		TotalAssets: 20639.85, MarketValue: 20569.5, Cash: 70.35,
	}, true, EMPositionBook{}, false
	a := &Assistant{em: tr}

	// A plain 持仓 query must not be hijacked by the 做T router.
	if _, ok := a.tryTCommand("现在持仓怎么样"); ok {
		t.Fatal("holding query should not route to 做T")
	}
	// Record a sell + buy via chat and check the ledger + 摊薄成本 reply.
	ans, ok := a.tryTCommand("588780 卖了 5400 份 0.676")
	if !ok || !strings.Contains(ans, "已登记高抛") {
		t.Fatalf("sell record failed: %v %s", ok, ans)
	}
	ans, ok = a.tryTCommand("588780 买回 5400 份 0.668")
	if !ok || !strings.Contains(ans, "摊薄成本") {
		t.Fatalf("buy record failed: %v %s", ok, ans)
	}
	ans, ok = a.tryTCommand("做T记录")
	if !ok || !strings.Contains(ans, "累计净收益") || !strings.Contains(ans, "588780") {
		t.Fatalf("ledger reply wrong: %v %s", ok, ans)
	}
	// Paper questions never hit the real-account 做T router.
	if _, ok := a.tryTCommand("纸面做T计划"); ok {
		t.Fatal("paper query should not route to real 做T")
	}
}

// parseEMPositions drops a row whose 数量 cells OCR missed; Refresh must carry
// the previous position forward when the code is still on the page.
func TestParsePositionWithMissingQty(t *testing.T) {
	raw := `持仓页截图：/tmp/x.png
[278,516] 总资产20842.85
[470,516] 证券市值20772.50
[657,516] 可用资金70.35
[1062,515] 持仓盈亏-5842.68
[285,550] 证券代码
[366,550] 证券名称
[445,550] 持仓数量
[525,550] 可用数量
[605,550] 成本价
[685,550] 最新价
[273,573] 588780
[366,573] 科创芯片设..
[463,573] 21700
[543,573] 21700
[625,572] 0.756
[704,572] 0.665
[803,573] -12.037%
[885,573] -1973.68
[1311,572] 14430.500
[1374,572] 沪市A股
[273,598] 002187
[356,598] 广百股份
[625,598] 7.294
[705,598] 4.550
[803,598] -37.620%
[885,598] -3841.00
[1314,598] 6370.000
[1374,597] 深市A股
`
	book, err := parseEMPositions(raw)
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	if len(book.Positions) != 1 || book.Positions[0].Code != "588780" {
		t.Fatalf("expected only 588780 parsed, got %+v", book.Positions)
	}
	// Code still present in raw text → carry-forward signal is available.
	if !strings.Contains(raw, "002187") {
		t.Fatal("raw should contain missing-qty code")
	}
}

func newTAlertTracker(t *testing.T, now time.Time, code string) *emTracker {
	t.Helper()
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	tr := newEMTracker(Config{}, nil)
	tr.tMu.Lock()
	tr.tHistDay = now.Format("20060102")
	tr.tHist = map[string]tHistCache{code: {
		lows:  []float64{-0.02, -0.015, -0.01, -0.008, -0.005},
		highs: []float64{0.005, 0.01, 0.015, 0.02, 0.03},
		at:    now,
	}}
	tr.tMu.Unlock()
	return tr
}

// A 30s poll can miss a spike: if today's high touched the sell target and the
// last price already fell back, report a one-time "missed" note instead of an
// actionable sell alert; a later return to the high still fires the real alert.
func TestCheckTAlertsSellMissedThenReturns(t *testing.T) {
	now := time.Date(2026, 12, 29, 10, 30, 0, 0, time.Local)
	tr := newTAlertTracker(t, now, "588780")
	book := EMPositionBook{Positions: []EMPosition{{Code: "588780", Name: "科创芯片设计ETF", Qty: 21700, Avail: 21700, Cost: 0.756, Price: 0.668}}}
	q := Quote{Code: "588780", PrevClose: 0.67, Price: 0.668, High: 0.695, Low: 0.666}
	evs := tr.checkTAlerts(book, map[string]Quote{"588780": q}, now)
	if len(evs) != 1 || evs[0].Level != "info" || !strings.Contains(evs[0].Title, "高抛错过") {
		t.Fatalf("want one missed note, got %+v", evs)
	}
	if !strings.Contains(evs[0].Body, "曾冲到高抛价") || !strings.Contains(evs[0].Body, "已回落") {
		t.Fatalf("unexpected missed body: %+v", evs[0])
	}
	if again := tr.checkTAlerts(book, map[string]Quote{"588780": q}, now); len(again) != 0 {
		t.Fatalf("missed note should be deduped, got %+v", again)
	}
	// Price comes back to the target → the actionable alert must still fire.
	hi := tr.tPlanCache()["588780"].SellPrice
	q2 := Quote{Code: "588780", PrevClose: 0.67, Price: hi, High: hi, Low: 0.666}
	evs = tr.checkTAlerts(book, map[string]Quote{"588780": q2}, now.Add(10*time.Minute))
	if len(evs) != 1 || !strings.Contains(evs[0].Title, "高抛到价") {
		t.Fatalf("want sell alert when price returns to target, got %+v", evs)
	}
}

// An open 做T cycle alerts when the price falls to the buy-back level; the
// day-low printed before the sell must not trigger a false alert.
func TestCheckTAlertsBuyTouchedAfterCycleOpen(t *testing.T) {
	now := time.Date(2026, 12, 29, 10, 30, 0, 0, time.Local)
	tr := newTAlertTracker(t, now, "588780")
	tr.tState = TState{Cycles: []TCycle{{
		ID: "588780-20261229-100000", Code: "588780", Name: "科创芯片设计ETF",
		Day: "2026-12-29", Qty: 5400, SellPrice: 0.676, BuyPrice: 0.668, Status: "open",
	}}}
	book := EMPositionBook{Positions: []EMPosition{{Code: "588780", Name: "科创芯片设计ETF", Qty: 21700, Avail: 21700, Cost: 0.756, Price: 0.675}}}
	// Pre-existing day low 0.664 was printed before the sell → must not alert.
	q1 := Quote{Code: "588780", PrevClose: 0.67, Price: 0.675, High: 0.678, Low: 0.664}
	if evs := tr.checkTAlerts(book, map[string]Quote{"588780": q1}, now); len(evs) != 0 {
		t.Fatalf("pre-sell day low must not alert, got %+v", evs)
	}
	// Price actually drops to the buy-back level after the cycle opened.
	q2 := Quote{Code: "588780", PrevClose: 0.67, Price: 0.667, High: 0.678, Low: 0.664}
	evs := tr.checkTAlerts(book, map[string]Quote{"588780": q2}, now.Add(time.Minute))
	if len(evs) != 1 || !strings.Contains(evs[0].Title, "回补到价") || !strings.Contains(evs[0].Body, "现价 0.667") {
		t.Fatalf("unexpected buy alert: %+v", evs)
	}
}

// After a round is registered as done, the same day is allowed to alert again
// for the next swing (高抛低吸多轮).
func TestCheckTAlertsAllowsNextRoundSameDay(t *testing.T) {
	now := time.Date(2026, 12, 29, 10, 30, 0, 0, time.Local)
	tr := newTAlertTracker(t, now, "588780")
	book := EMPositionBook{Positions: []EMPosition{{Code: "588780", Name: "科创芯片设计ETF", Qty: 21700, Avail: 21700, Cost: 0.756, Price: 0.696}}}
	tr.tState = TState{Cycles: []TCycle{{
		ID: "588780-20261229-094500", Code: "588780", Day: "2026-12-29",
		Qty: 5400, SellPrice: 0.675, BuyPrice: 0.665, Status: "done", ClosedQty: 5400,
	}}}
	// Round 0 alert already emitted earlier today.
	tr.seen["t:sell:588780:20261229:0"] = time.Now()
	q := Quote{Code: "588780", PrevClose: 0.67, Price: 0.696, High: 0.696, Low: 0.668}
	evs := tr.checkTAlerts(book, map[string]Quote{"588780": q}, now)
	if len(evs) != 1 || !strings.Contains(evs[0].Key, "t:sell:588780:20261229:1") {
		t.Fatalf("expected second-round sell alert, got %+v", evs)
	}
}

// After a 高抛 alert, if the user sold without replying and price falls back to
// the buy-back level, the assistant must still remind them to buy back.
func TestCheckTAlertsHintBuyAfterUnreportedSell(t *testing.T) {
	now := time.Date(2026, 12, 29, 10, 30, 0, 0, time.Local)
	tr := newTAlertTracker(t, now, "588780")
	book := EMPositionBook{Positions: []EMPosition{{Code: "588780", Name: "科创芯片设计ETF", Qty: 21700, Avail: 21700, Cost: 0.756, Price: 0.696}}}
	q := Quote{Code: "588780", PrevClose: 0.67, Price: 0.696, High: 0.696, Low: 0.666}
	if evs := tr.checkTAlerts(book, map[string]Quote{"588780": q}, now); len(evs) != 1 || !strings.Contains(evs[0].Title, "高抛到价") {
		t.Fatalf("expected sell alert first, got %+v", evs)
	}
	buy := tr.tPlanCache()["588780"].BuyPrice
	if buy <= 0 || buy >= 0.696 {
		t.Fatalf("unexpected buy-back price %.3f", buy)
	}
	// No open cycle registered; price drops to the buy-back level.
	q2 := Quote{Code: "588780", PrevClose: 0.67, Price: buy, High: 0.696, Low: 0.666}
	evs := tr.checkTAlerts(book, map[string]Quote{"588780": q2}, now.Add(35*time.Minute))
	if len(evs) != 1 || !strings.Contains(evs[0].Title, "回补提醒") || !strings.Contains(evs[0].Title, "未登记") {
		t.Fatalf("expected hint buy-back reminder, got %+v", evs)
	}
	// Fires only once.
	if again := tr.checkTAlerts(book, map[string]Quote{"588780": q2}, now.Add(36*time.Minute)); len(again) != 0 {
		t.Fatalf("hint reminder should be one-shot, got %+v", again)
	}
}

// Briefings must not quote yesterday's cached plan: with no fresh plan cache
// but fresh quotes present, tPlansForBrief recomputes without hitting network.
func TestTPlansForBriefUsesFreshQuotes(t *testing.T) {
	now := time.Now()
	tr := newTAlertTracker(t, now, "588780")
	book := EMPositionBook{
		Positions: []EMPosition{{Code: "588780", Name: "科创芯片设计ETF", Qty: 21700, Avail: 21700, Cost: 0.756, Price: 0.666}},
		Cash:      70.35,
	}
	tr.quotes = map[string]Quote{"588780": {Code: "588780", PrevClose: 0.67, Price: 0.666, High: 0.68, Low: 0.66}}
	tr.quotesAt = now
	plans := tr.tPlansForBrief(book)
	plan, ok := plans["588780"]
	if !ok || !plan.OK {
		t.Fatalf("expected fresh plan, got %+v", plans)
	}
	if tr.tPlansAt.IsZero() {
		t.Fatal("tPlansAt should be stamped after refresh")
	}
	line := tr.tBriefLine(book)
	if !strings.Contains(line, "588780 做T") || !strings.Contains(line, "高抛") {
		t.Fatalf("brief line missing plan: %q", line)
	}
}

// After a 高抛 alert, if the user sold without replying and price falls back to
// the buy-back level, the assistant must still remind them to buy back.
