package main

// realt.go — 实盘做T（高抛低吸 · 降低持仓成本）小助理。
//
// 边界（务必守住）：
//   - 只读建议：小助理没有券商交易通道（mcp 已 deny em_place_order / em_cancel_order）。
//     所谓「高抛 / 回补」只是到价提醒 + 挂单价与份数的测算，实际下单由用户在东方财富
//     手动完成；成交后用户回复一句（如「588780 卖了 5400 份 0.676」）登记做T台账。
//   - 先卖后买：实盘可用资金只有几十元，做不了先买后卖的正T，只做「先高抛一部分、
//     回落后原量接回」的反向T；14:45 还没回落到回补价就提醒用户决定：按现价买回保份额，
//     或保留减仓（不追高）。
//   - 费用门槛：一轮做T的价差必须先覆盖双边佣金（最低 5 元）+ 印花税/过户费 + 目标利润，
//     覆盖不了就不做；份数太小会被最低佣金吃掉时自动放大份数（不超过可用数量）。
//   - 区间不是随机猜：历史 5 分钟 K 线聚合出「每日高点/低点相对昨收」的分布分位，
//     再用今日已见高低点 + 剩余交易时间收敛，得到今日高点/低点的 P10~P90 概率区间。

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

// ---------------------------------------------------------------------------
// Config
// ---------------------------------------------------------------------------

// TConfig tunes the read-only real-account 做T assistant. Zero values mean
// conservative defaults; the user can override any field under "real_t" in
// ~/.config/selectstock-assistant/config.json.
type TConfig struct {
	Enabled        *bool   `json:"enabled,omitempty"`
	QtyRatio       float64 `json:"qty_ratio,omitempty"`         // 每轮用可用持仓的比例（默认 0.25）
	MaxQty         int     `json:"max_qty,omitempty"`           // 每轮份数上限（0=不额外限制）
	TargetProfit   float64 `json:"target_profit_pct,omitempty"` // 扣费后目标净赚（默认 0.4%）
	MinSpread      float64 `json:"min_spread_pct,omitempty"`    // 一轮最小价差（默认 0.7%）
	MaxSpread      float64 `json:"max_spread_pct,omitempty"`    // 一轮最大价差（默认 2.5%）
	CommissionRate float64 `json:"commission_rate,omitempty"`   // 佣金率（默认 0.00025）
	MinCommission  float64 `json:"min_commission,omitempty"`    // 单笔最低佣金（默认 5 元）
	StampDutyRate  float64 `json:"stamp_duty_rate,omitempty"`   // 印花税（卖出，股票，默认 0.0005）
	TransferRate   float64 `json:"transfer_rate,omitempty"`     // 过户费（股票，默认 0.00001）
	ForceBackAt    string  `json:"force_back_at,omitempty"`     // 尾盘回补提醒时间（默认 14:45）
}

func (c TConfig) enabled() bool             { return c.Enabled == nil || *c.Enabled }
func (c TConfig) qtyRatio() float64         { if c.QtyRatio > 0 && c.QtyRatio <= 1 { return c.QtyRatio }; return 0.25 }
func (c TConfig) targetProfit() float64     { if c.TargetProfit > 0 { return c.TargetProfit }; return 0.4 }
func (c TConfig) minSpread() float64        { if c.MinSpread > 0 { return c.MinSpread }; return 0.7 }
func (c TConfig) maxSpread() float64        { if c.MaxSpread > 0 { return c.MaxSpread }; return 2.5 }
func (c TConfig) commRate() float64         { if c.CommissionRate > 0 { return c.CommissionRate }; return 0.00025 }
func (c TConfig) minComm() float64          { if c.MinCommission > 0 { return c.MinCommission }; return 5 }
func (c TConfig) stampRate() float64        { if c.StampDutyRate > 0 { return c.StampDutyRate }; return 0.0005 }
func (c TConfig) transferRate() float64     { if c.TransferRate > 0 { return c.TransferRate }; return 0.00001 }
func (c TConfig) forceBackAt() string       { if c.ForceBackAt != "" { return c.ForceBackAt }; return "14:45" }

// ---------------------------------------------------------------------------
// 纯函数：价格精度、涨跌停、交易进度、分位
// ---------------------------------------------------------------------------

func tClamp(x, lo, hi float64) float64 {
	if x < lo {
		return lo
	}
	if x > hi {
		return hi
	}
	return x
}

// isETFCode reports whether the code is an exchange-traded fund (price tick
// 0.001, no stamp duty, 10%/20% limit depending on board).
func isETFCode(code string) bool {
	if len(code) != 6 {
		return false
	}
	if code[0] == '5' {
		return true
	}
	return strings.HasPrefix(code, "15") || strings.HasPrefix(code, "16") || strings.HasPrefix(code, "18")
}

// priceTick is the minimum quote unit: 0.001 for funds, 0.01 for stocks.
func priceTick(code string) float64 {
	if isETFCode(code) {
		return 0.001
	}
	return 0.01
}

// limitPct returns the daily price limit ratio for a code.
func limitPct(code string) float64 {
	if isETFCode(code) {
		if strings.HasPrefix(code, "588") || strings.HasPrefix(code, "159") {
			return 0.2
		}
		return 0.1
	}
	switch {
	case strings.HasPrefix(code, "688"), strings.HasPrefix(code, "689"):
		return 0.2
	case strings.HasPrefix(code, "300"), strings.HasPrefix(code, "301"):
		return 0.2
	case strings.HasPrefix(code, "8"), strings.HasPrefix(code, "4"):
		return 0.3
	}
	return 0.1
}

func roundToTick(v, tick float64) float64 {
	if tick <= 0 {
		tick = 0.01
	}
	return math.Round((v+1e-9)/tick) * tick
}

// fmtPrice renders a price with the right decimals for the board.
func fmtPrice(code string, v float64) string {
	if priceTick(code) < 0.01 {
		return fmt.Sprintf("%.3f", v)
	}
	return fmt.Sprintf("%.2f", v)
}

// sessionElapsed returns the fraction of the 4-hour continuous session done.
func sessionElapsed(now time.Time) float64 {
	m := now.Hour()*60 + now.Minute()
	switch {
	case m <= 9*60+30:
		return 0
	case m <= 11*60+30:
		return float64(m-(9*60+30)) / 240
	case m <= 13*60:
		return 0.5
	case m <= 15*60:
		return 0.5 + float64(m-13*60)/240
	default:
		return 1
	}
}

func tPercentile(vals []float64, q float64) float64 {
	if len(vals) == 0 {
		return 0
	}
	s := append([]float64(nil), vals...)
	sort.Float64s(s)
	if len(s) == 1 {
		return s[0]
	}
	pos := tClamp(q, 0, 1) * float64(len(s)-1)
	lo := int(pos)
	hi := lo + 1
	if hi >= len(s) {
		hi = len(s) - 1
	}
	frac := pos - float64(lo)
	return s[lo]*(1-frac) + s[hi]*frac
}

// ---------------------------------------------------------------------------
// 历史 5 分钟 K 线 → 日内高低点分布
// ---------------------------------------------------------------------------

type k5Bar struct {
	Date                   string // "YYYYMMDDHHMM"
	Open, Close, High, Low float64
}

// parseMkline parses Tencent mkline JSON (data.<sym>.m5 rows:
// [time, open, close, high, low, volume, ...]).
func parseMkline(payload []byte, sym string) []k5Bar {
	var resp struct {
		Data map[string]struct {
			M5 [][]interface{} `json:"m5"`
		} `json:"data"`
	}
	if json.Unmarshal(payload, &resp) != nil {
		return nil
	}
	node, ok := resp.Data[sym]
	if !ok {
		return nil
	}
	num := func(v interface{}) float64 {
		switch x := v.(type) {
		case string:
			f, _ := strconv.ParseFloat(strings.TrimSpace(x), 64)
			return f
		case float64:
			return x
		}
		return 0
	}
	out := make([]k5Bar, 0, len(node.M5))
	for _, row := range node.M5 {
		if len(row) < 5 {
			continue
		}
		ts, _ := row[0].(string)
		if len(ts) < 12 {
			continue
		}
		b := k5Bar{Date: ts, Open: num(row[1]), Close: num(row[2]), High: num(row[3]), Low: num(row[4])}
		if b.High <= 0 || b.Low <= 0 || b.Close <= 0 || b.High < b.Low {
			continue
		}
		out = append(out, b)
	}
	return out
}

// dailyExtremesFromBars aggregates 5m bars per day and returns each completed
// day's (low/prev_close-1, high/prev_close-1). Days >= today are skipped so the
// live session never leaks into the historical distribution.
func dailyExtremesFromBars(bars []k5Bar, today string) (lows, highs []float64) {
	type agg struct{ high, low, close float64 }
	byDay := map[string]*agg{}
	var order []string
	for _, b := range bars {
		if len(b.Date) < 8 {
			continue
		}
		day := b.Date[:8]
		if today != "" && day >= today {
			continue
		}
		a, ok := byDay[day]
		if !ok {
			byDay[day] = &agg{high: b.High, low: b.Low, close: b.Close}
			order = append(order, day)
			continue
		}
		if b.High > a.high {
			a.high = b.High
		}
		if b.Low < a.low {
			a.low = b.Low
		}
		a.close = b.Close
	}
	sort.Strings(order)
	prev := 0.0
	for _, d := range order {
		a := byDay[d]
		if prev > 0 {
			lows = append(lows, a.low/prev-1)
			highs = append(highs, a.high/prev-1)
		}
		prev = a.close
	}
	return lows, highs
}

// ---------------------------------------------------------------------------
// 纯函数：今日高低点概率区间
// ---------------------------------------------------------------------------

var tQuantiles = []float64{0.1, 0.25, 0.5, 0.75, 0.9}

type dayBands struct {
	PrevClose, Last, SeenLow, SeenHigh float64
	LimitUp, LimitDown                 float64
	LowPx, HighPx                      map[float64]float64
	Elapsed, TimeLeft                  float64
	HistDays                           int
	Source                             string
}

// estimateDayBands estimates today's low/high probability quantiles. Pure.
func estimateDayBands(q Quote, lows, highs []float64, elapsed, limitUp, limitDown float64) dayBands {
	pc := q.PrevClose
	if pc <= 0 {
		pc = q.Price
	}
	last := q.Price
	if last <= 0 {
		last = pc
	}
	lu, ld := limitUp, limitDown
	if lu <= 0 {
		lu = pc * (1 + limitPct(""))
	}
	if ld <= 0 {
		ld = pc * (1 - limitPct(""))
	}
	seenLow, seenHigh := q.Low, q.High
	if seenLow <= 0 || seenLow > last {
		seenLow = last
	}
	if seenHigh < last {
		seenHigh = last
	}
	elapsed = tClamp(elapsed, 0, 1)
	timeLeft := math.Max(0.05, 1-elapsed)
	histDays := len(lows)
	source := "hist_5m"
	if len(lows) < 3 || len(highs) < 3 {
		source = "fallback_amp"
		amp := 0.03
		lows = []float64{-amp, -amp * 0.75, -amp * 0.5, -amp * 0.25}
		highs = []float64{amp * 0.25, amp * 0.5, amp * 0.75, amp}
	}
	seenLowDip := math.Min(0, seenLow/pc-1)
	seenHighRip := math.Max(0, seenHigh/pc-1)
	b := dayBands{
		PrevClose: pc, Last: last, SeenLow: seenLow, SeenHigh: seenHigh,
		LimitUp: lu, LimitDown: ld, Elapsed: elapsed, TimeLeft: timeLeft,
		HistDays: histDays, Source: source,
		LowPx: map[float64]float64{}, HighPx: map[float64]float64{},
	}
	for _, qq := range tQuantiles {
		hl := tPercentile(lows, qq)  // 历史该分位跌幅（负）
		hh := tPercentile(highs, qq) // 历史该分位涨幅（正）
		lowPct := tClamp(math.Min(hl, math.Min(seenLowDip, hl*timeLeft)), ld/pc-1, 0)
		highPct := tClamp(math.Max(hh, math.Max(seenHighRip, hh*timeLeft)), 0, lu/pc-1)
		b.LowPx[qq] = tClamp(pc*(1+lowPct), ld, last)
		b.HighPx[qq] = tClamp(pc*(1+highPct), last, lu)
	}
	return b
}

// ---------------------------------------------------------------------------
// 纯函数：费用
// ---------------------------------------------------------------------------

// tFee is the round-trip cost estimate for one leg (commission with a floor,
// stamp duty on stock sells, transfer fee on stocks).
func tFee(qty int, price float64, code, side string, cfg TConfig) float64 {
	amt := float64(qty) * price
	if amt <= 0 {
		return 0
	}
	fee := math.Max(amt*cfg.commRate(), cfg.minComm())
	if !isETFCode(code) {
		if side == "sell" {
			fee += amt * cfg.stampRate()
		}
		fee += amt * cfg.transferRate()
	}
	return math.Round(fee*100) / 100
}

// ---------------------------------------------------------------------------
// 纯函数：做T计划
// ---------------------------------------------------------------------------

// TPlan is one position's 做T (sell-high / buy-back) suggestion.
type TPlan struct {
	Code, Name    string
	IsETF         bool
	QtyTotal      int
	Avail         int
	AvailInferred bool
	Qty           int // 每轮做T份数（整手）
	SellPrice     float64
	BuyPrice      float64
	SpreadPct     float64
	FeeBoth       float64
	EstProfit     float64
	CostNow       float64
	CostAfter     float64
	Bands         dayBands
	Source        string
	OK            bool
	Note          string
}

// buildTPlan derives the 高抛价 / 回补价 / 份数 / 预期降本 for a position.
// Pure: quote, history slices, clock and config are all injected.
func buildTPlan(p EMPosition, q Quote, lows, highs []float64, now time.Time, cfg TConfig) TPlan {
	plan := TPlan{Code: p.Code, Name: p.Name, IsETF: isETFCode(p.Code), QtyTotal: p.Qty, CostNow: p.Cost, Source: "none"}
	if p.Qty <= 0 || p.Cost <= 0 {
		plan.Note = "无持仓或成本缺失"
		return plan
	}
	if q.Price <= 0 {
		plan.Note = "暂无实时行情"
		return plan
	}
	tick := priceTick(p.Code)
	lim := limitPct(p.Code)
	pc := q.PrevClose
	if pc <= 0 {
		pc = q.Price
	}
	lu := roundToTick(pc*(1+lim), tick)
	ld := roundToTick(pc*(1-lim), tick)

	avail := p.Avail
	if avail <= 0 {
		avail = p.Qty
		plan.AvailInferred = true
	}
	if avail > p.Qty {
		avail = p.Qty
	}
	plan.Avail = avail
	lot := 100
	availLots := avail / lot * lot
	if availLots < lot {
		plan.Note = "可用数量不足一手"
		return plan
	}

	bands := estimateDayBands(q, lows, highs, sessionElapsed(now), lu, ld)
	plan.Bands = bands
	plan.Source = bands.Source

	// 高抛价 = 今日高点分布 P75（受已见高点与现价约束，天然 >= 现价）
	H := roundToTick(bands.HighPx[0.75], tick)
	if H < q.Price {
		H = math.Ceil((q.Price-1e-9)/tick) * tick
	}
	if H > lu {
		H = lu
	}
	if H <= 0 {
		plan.Note = "高抛价异常"
		return plan
	}

	feeBothAt := func(qty int) (float64, float64) {
		f := tFee(qty, H, p.Code, "sell", cfg) + tFee(qty, H, p.Code, "buy", cfg)
		pct := f / (H * float64(qty)) * 100
		return f, math.Max(cfg.minSpread(), pct+cfg.targetProfit())
	}

	qty := availLots
	if r := int(float64(avail)*cfg.qtyRatio()/float64(lot)) * lot; r >= lot {
		qty = r
	}
	if cfg.MaxQty >= lot && qty > cfg.MaxQty {
		qty = cfg.MaxQty / lot * lot
	}
	_, ms := feeBothAt(qty)
	// 份数太小会被最低佣金吃掉 → 自动放大份数（价差仍须在 max_spread 内）
	for ms > cfg.maxSpread() && qty*2 <= availLots {
		qty *= 2
		if cfg.MaxQty >= lot && qty > cfg.MaxQty {
			qty = cfg.MaxQty / lot * lot
			_, ms = feeBothAt(qty)
			break
		}
		_, ms = feeBothAt(qty)
	}
	if ms > cfg.maxSpread() {
		plan.Note = fmt.Sprintf("份数 %d 的价差需 %.2f%% 才覆盖费用，超过上限 %.2f%%，不建议做T", qty, ms, cfg.maxSpread())
		return plan
	}

	// 回补价：低点分布 P75（更容易触及）与 高抛价×(1-最小价差) 取低者，且不深于 max_spread
	target := math.Min(bands.LowPx[0.75], H*(1-ms/100))
	floor := H * (1 - cfg.maxSpread()/100)
	L := roundToTick(math.Max(target, floor), tick)
	// Tick rounding can nudge the spread just past the min/max bounds; walk it
	// back inside the band so the quoted spread is always honest.
	for i := 0; i < 4 && (H-L)/H*100 > cfg.maxSpread()+0.02 && L+tick < H; i++ {
		L = roundToTick(L+tick, tick)
	}
	for i := 0; i < 4 && (H-L)/H*100 < ms && L-tick > ld; i++ {
		L = roundToTick(L-tick, tick)
	}
	if L >= H {
		L = roundToTick(H-tick, tick)
	}
	if L < ld {
		L = ld
	}
	if L <= 0 || L >= H {
		plan.Note = "回补价异常"
		return plan
	}

	feeBoth := tFee(qty, H, p.Code, "sell", cfg) + tFee(qty, L, p.Code, "buy", cfg)
	est := (H-L)*float64(qty) - feeBoth

	plan.Qty = qty
	plan.SellPrice = H
	plan.BuyPrice = L
	plan.SpreadPct = (H - L) / H * 100
	plan.FeeBoth = feeBoth
	plan.EstProfit = math.Round(est*100) / 100
	plan.CostAfter = (p.Cost*float64(p.Qty) - est) / float64(p.Qty)
	plan.OK = est > 0
	if !plan.OK {
		plan.Note = "价差不足以覆盖费用，不建议做"
	}
	return plan
}

// ---------------------------------------------------------------------------
// 做T台账（纯数据结构 + 结算逻辑）
// ---------------------------------------------------------------------------

// TCycle is one 做T round: sell leg first, buy-back leg closes it.
type TCycle struct {
	ID         string    `json:"id"`
	Code       string    `json:"code"`
	Name       string    `json:"name"`
	Day        string    `json:"day"`
	Qty        int       `json:"qty"`
	SellPrice  float64   `json:"sell_price"`
	SellAt     time.Time `json:"sell_at"`
	BuyPrice   float64   `json:"buy_price,omitempty"`
	BuyAt      time.Time `json:"buy_at,omitempty"`
	Status     string    `json:"status"` // open | done | cancelled
	Fee        float64   `json:"fee"`
	Realized   float64   `json:"realized"`
	CostBefore float64   `json:"cost_before"`
	QtyTotal   int       `json:"qty_total"`
	ClosedQty  int       `json:"closed_qty,omitempty"`
}

// TState is the persisted 做T ledger.
type TState struct {
	Cycles      []TCycle `json:"cycles"`
	CumRealized float64  `json:"cum_realized"`
	UpdatedAt   time.Time `json:"updated_at,omitempty"`
}

func tStatePath() string {
	return filepath.Join(filepath.Dir(configPath()), "real_t_state.json")
}

func loadTState() TState {
	var st TState
	raw, err := os.ReadFile(tStatePath())
	if err != nil {
		return st
	}
	if json.Unmarshal(raw, &st) != nil {
		return TState{}
	}
	return st
}

func saveTState(st TState) {
	out, err := json.MarshalIndent(st, "", "  ")
	if err != nil {
		return
	}
	p := tStatePath()
	tmp := p + ".tmp"
	if os.WriteFile(tmp, out, 0600) != nil {
		return
	}
	_ = os.Rename(tmp, p)
}

func openTCycle(st TState, code string) *TCycle {
	for i := len(st.Cycles) - 1; i >= 0; i-- {
		if st.Cycles[i].Code == code && st.Cycles[i].Status == "open" {
			return &st.Cycles[i]
		}
	}
	return nil
}

func tRealizedForCode(st TState, code string) float64 {
	sum := 0.0
	for _, c := range st.Cycles {
		if c.Code == code {
			sum += c.Realized
		}
	}
	return sum
}

// tAdjustedCost is the 摊薄成本 after realized 做T profits: (原成本×总量 − 累计净收益)/总量.
func tAdjustedCost(cost float64, qtyTotal int, realized float64) float64 {
	if qtyTotal <= 0 {
		return cost
	}
	return (cost*float64(qtyTotal) - realized) / float64(qtyTotal)
}

// applyTFill records a user-reported fill. side is "sell" (高抛) or "buy" (回补).
// Pure: returns the updated state and a human message. Partial buy-backs are
// supported and accumulate realized PnL on the open cycle.
func applyTFill(st TState, side, code, name string, qty int, price, cost float64, qtyTotal int, now time.Time, cfg TConfig) (TState, string, error) {
	code = strings.TrimSpace(code)
	if code == "" || qty <= 0 || price <= 0 {
		return st, "", errors.New("缺少代码、数量或价格")
	}
	switch side {
	case "sell":
		if open := openTCycle(st, code); open != nil {
			return st, "", fmt.Errorf("已有一笔未回补的高抛：%s %d 份 @%.3f，请先登记买回或「取消做T %s」", code, open.Qty, open.SellPrice, code)
		}
		fee := tFee(qty, price, code, "sell", cfg)
		c := TCycle{
			ID:   fmt.Sprintf("%s-%s", code, now.Format("20060102-150405")),
			Code: code, Name: name, Day: now.Format("2006-01-02"),
			Qty: qty, SellPrice: price, SellAt: now, Status: "open",
			Fee: fee, CostBefore: cost, QtyTotal: qtyTotal,
		}
		st.Cycles = append(st.Cycles, c)
		st.UpdatedAt = now
		msg := fmt.Sprintf("已登记高抛：%s %s %d 份 @%s（卖出费用约 ¥%.2f）。现在等回补，回补成交后回我「%s 买回 %d 份 价格」。",
			code, name, qty, fmtPrice(code, price), fee, code, qty)
		return st, msg, nil
	case "buy":
		idx := -1
		for i := len(st.Cycles) - 1; i >= 0; i-- {
			if st.Cycles[i].Code == code && st.Cycles[i].Status == "open" {
				idx = i
				break
			}
		}
		if idx < 0 {
			return st, "", fmt.Errorf("%s 没有未回补的高抛记录，先回我「%s 卖了 X 份 价格」", code, code)
		}
		c := &st.Cycles[idx]
		if qty > c.Qty {
			return st, "", fmt.Errorf("买回 %d 份超过未回补的 %d 份", qty, c.Qty)
		}
		sellFeePart := math.Round(c.Fee*float64(qty)/float64(c.Qty)*100) / 100
		buyFee := tFee(qty, price, code, "buy", cfg)
		realized := math.Round(((c.SellPrice-price)*float64(qty)-sellFeePart-buyFee)*100) / 100
		c.Fee = math.Round((c.Fee-sellFeePart)*100) / 100
		c.Qty -= qty
		c.ClosedQty += qty
		c.BuyPrice = price
		c.BuyAt = now
		c.Realized = math.Round((c.Realized+realized)*100) / 100
		closed := c.Qty == 0
		if closed {
			c.Status = "done"
		}
		remaining := c.Qty
		st.CumRealized = math.Round((st.CumRealized+realized)*100) / 100
		st.UpdatedAt = now
		perCode := tRealizedForCode(st, code)
		adj := tAdjustedCost(cost, qtyTotal, perCode)
		var sb strings.Builder
		fmt.Fprintf(&sb, "已登记回补：%s %d 份 @%s，本轮净收益 %+.2f 元（含费 ¥%.2f）。", code, qty, fmtPrice(code, price), realized, sellFeePart+buyFee)
		if !closed {
			fmt.Fprintf(&sb, "还有 %d 份未回补。", remaining)
		}
		fmt.Fprintf(&sb, "\n%s 累计做T净收益 %+.2f 元 → 摊薄成本 %.4f（原 %.4f，%d 份）。",
			code, perCode, adj, cost, qtyTotal)
		if cost > 0 && price < adj {
			fmt.Fprintf(&sb, "\n现价 %s 仍低于摊薄成本 %s，回本还需 %+.2f%%。", fmtPrice(code, price), fmtPrice(code, adj), (adj/price-1)*100)
		}
		return st, sb.String(), nil
	}
	return st, "", errors.New("只支持 卖 / 买回 两种登记")
}

// ---------------------------------------------------------------------------
// 取数（I/O 隔离）
// ---------------------------------------------------------------------------

func quoteSym(code string) string {
	prefix := "sh"
	if strings.HasPrefix(code, "0") || strings.HasPrefix(code, "3") {
		prefix = "sz"
	}
	if strings.HasPrefix(code, "8") || strings.HasPrefix(code, "4") {
		prefix = "bj"
	}
	return prefix + code
}

// fetchHistExtremes pulls ~320 5m bars from Tencent and returns the daily
// high/low distribution relative to the previous close (completed days only).
func fetchHistExtremes(code, today string) ([]float64, []float64) {
	if len(code) != 6 {
		return nil, nil
	}
	sym := quoteSym(code)
	url := "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/kline/mkline?param=" + sym + ",m5,,640"
	cl := &http.Client{Timeout: 6 * time.Second}
	resp, err := cl.Get(url)
	if err != nil {
		return nil, nil
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return nil, nil
	}
	b, err := io.ReadAll(io.LimitReader(resp.Body, 2<<20))
	if err != nil {
		return nil, nil
	}
	bars := parseMkline(b, sym)
	return dailyExtremesFromBars(bars, today)
}

// ---------------------------------------------------------------------------
// Tracker 集成
// ---------------------------------------------------------------------------

type tHistCache struct {
	lows, highs []float64
	at          time.Time
}

// initT wires the 做T config and ledger into the tracker.
func (t *emTracker) initT(cfg *TConfig) {
	if cfg != nil {
		t.tCfg = *cfg
	}
	t.tState = loadTState()
	t.tPlans = map[string]TPlan{}
	t.tHints = map[string]tHint{}
	t.tOpenLow = map[string]float64{}
	t.tHist = map[string]tHistCache{}
}

func (t *emTracker) histFor(code string, now time.Time) ([]float64, []float64) {
	day := now.Format("20060102")
	t.tMu.Lock()
	if t.tHistDay != day || t.tHist == nil {
		t.tHistDay = day
		t.tHist = map[string]tHistCache{}
	}
	if h, ok := t.tHist[code]; ok {
		t.tMu.Unlock()
		return h.lows, h.highs
	}
	t.tMu.Unlock()
	lows, highs := fetchHistExtremes(code, day)
	t.tMu.Lock()
	if t.tHist == nil || t.tHistDay != day {
		t.tMu.Unlock()
		return lows, highs
	}
	t.tHist[code] = tHistCache{lows: lows, highs: highs, at: now}
	t.tMu.Unlock()
	return lows, highs
}

func forceBackReached(now time.Time, hhmm string) bool {
	parts := strings.Split(strings.TrimSpace(hhmm), ":")
	if len(parts) != 2 {
		return false
	}
	h, _ := strconv.Atoi(parts[0])
	m, _ := strconv.Atoi(parts[1])
	return now.Hour()*60+now.Minute() >= h*60+m
}

// buildTPlans computes today's plan for every position using cached quotes.
// Used by UI/prompt/commands without triggering HTTP itself (quotes injected).
func (t *emTracker) buildTPlans(book EMPositionBook, qs map[string]Quote, now time.Time) map[string]TPlan {
	out := map[string]TPlan{}
	if t == nil || len(book.Positions) == 0 {
		return out
	}
	for _, p := range book.Positions {
		q, ok := qs[p.Code]
		if !ok || q.Price <= 0 {
			continue
		}
		lows, highs := t.histFor(p.Code, now)
		out[p.Code] = buildTPlan(p, q, lows, highs, now, t.tCfg)
	}
	return out
}

// tHint remembers a 高抛 alert we fired today so that, even if the user sold
// in the broker without replying, we can still remind them when price falls
// back to the buy-back level.
type tHint struct {
	SellPrice float64
	BuyPrice  float64
	Qty       int
	Day       string
	At        time.Time
	LowAfter  float64 // lowest price observed since the alert
}

// noteCycleLow tracks the lowest price seen while a 做T cycle is open, so the
// buy-back alert never uses a day-low that printed before the user sold.
func (t *emTracker) noteCycleLow(cycleID string, price float64) float64 {
	t.tMu.Lock()
	defer t.tMu.Unlock()
	if t.tOpenLow == nil || len(t.tOpenLow) > 32 {
		t.tOpenLow = map[string]float64{}
	}
	lo, ok := t.tOpenLow[cycleID]
	if !ok || price < lo {
		lo = price
		t.tOpenLow[cycleID] = lo
	}
	return lo
}

// seenWithin reports whether a dedup key was already used within window.
func (t *emTracker) seenWithin(key string, window time.Duration) bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	last, ok := t.seen[key]
	return ok && time.Since(last) < window
}

func belowBuyNote(plan TPlan, price float64) string {
	switch {
	case price < plan.BuyPrice:
		return fmt.Sprintf("（已低于当时回补价 %s）", fmtPrice(plan.Code, plan.BuyPrice))
	case price == plan.BuyPrice:
		return fmt.Sprintf("（已到当时回补价 %s 附近）", fmtPrice(plan.Code, plan.BuyPrice))
	}
	return ""
}

func (t *emTracker) setTHint(code string, h tHint) {
	t.tMu.Lock()
	if t.tHints == nil {
		t.tHints = map[string]tHint{}
	}
	t.tHints[code] = h
	t.tMu.Unlock()
}

func (t *emTracker) getTHint(code string) (tHint, bool) {
	t.tMu.Lock()
	defer t.tMu.Unlock()
	h, ok := t.tHints[code]
	return h, ok
}

func (t *emTracker) clearTHint(code string) {
	t.tMu.Lock()
	delete(t.tHints, code)
	t.tMu.Unlock()
}

// tClosedRounds counts completed 做T rounds for code on a given day so the
// alert dedup keys allow another round after one is finished.
func tClosedRounds(st TState, code string, now time.Time) int {
	day := now.Format("2006-01-02")
	n := 0
	for _, c := range st.Cycles {
		if c.Code == code && c.Day == day && c.Status == "done" {
			n++
		}
	}
	return n
}

// checkTAlerts watches 高抛 / 回补 / 尾盘回补 triggers during the session.
// Read-only: it only emits alerts; the user places orders manually.
func (t *emTracker) checkTAlerts(book EMPositionBook, qs map[string]Quote, now time.Time) []ProactiveEvent {
	if t == nil || !t.tCfg.enabled() || len(book.Positions) == 0 {
		return nil
	}
	cfg := t.tCfg
	day := now.Format("20060102")
	t.tMu.Lock()
	st := t.tState
	t.tMu.Unlock()
	var out []ProactiveEvent
	plans := map[string]TPlan{}
	for _, p := range book.Positions {
		q, ok := qs[p.Code]
		if !ok || q.Price <= 0 {
			continue
		}
		lows, highs := t.histFor(p.Code, now)
		plan := buildTPlan(p, q, lows, highs, now, cfg)
		plans[p.Code] = plan
		tk := priceTick(p.Code)
		open := openTCycle(st, p.Code)
		if open == nil {
			if !plan.OK {
				continue
			}
			// Detect the touch with the intraday high as well: a 30s poll can
			// miss a spike that printed and fell back between ticks. Only an
			// at-price touch is actionable; a pullback is reported as "missed"
			// so a later return to the high can still fire the real alert.
			atNow := q.Price >= plan.SellPrice-tk/2
			touched := atNow || (q.High > 0 && q.High >= plan.SellPrice-tk/2)
			round := tClosedRounds(st, p.Code, now)
			if atNow {
				key := fmt.Sprintf("t:sell:%s:%s:%d", p.Code, day, round)
				if t.allow(key, 12*time.Hour) {
					out = append(out, ProactiveEvent{
						Key: key, Level: "warn",
						Title: fmt.Sprintf("做T·高抛到价 %s %s", p.Code, fmtPrice(p.Code, plan.SellPrice)),
						Body: fmt.Sprintf("现价 %s 已到今日高点 P75（%s，已见高 %s）。可卖 %d 份，回补价 %s（价差 %.2f%%），完成一轮预估净赚 ¥%.2f，摊薄成本 %.4f→%.4f。",
							fmtPrice(p.Code, q.Price), fmtPrice(p.Code, plan.SellPrice), fmtPrice(p.Code, q.High),
							plan.Qty, fmtPrice(p.Code, plan.BuyPrice), plan.SpreadPct, plan.EstProfit, plan.CostNow, plan.CostAfter),
						Advice: fmt.Sprintf("在东方财富手动挂限价卖单 %s×%d份；成交后回我「%s 卖了 %d 份 %s」登记，我接着盯回补价。小助理不代下单。",
							fmtPrice(p.Code, plan.SellPrice), plan.Qty, p.Code, plan.Qty, fmtPrice(p.Code, plan.SellPrice)),
					})
					t.setTHint(p.Code, tHint{SellPrice: plan.SellPrice, BuyPrice: plan.BuyPrice, Qty: plan.Qty, Day: day, At: now, LowAfter: q.Price})
				}
			} else if touched && now.Hour()*60+now.Minute() < 15*60 {
				// A missed-high note is only useful while there is still time to
				// act; skip it in the closing window / after the close.
				sellKey := fmt.Sprintf("t:sell:%s:%s:%d", p.Code, day, round)
				key := fmt.Sprintf("t:sellmiss:%s:%s:%d", p.Code, day, round)
				if !t.seenWithin(sellKey, 12*time.Hour) && t.allow(key, 12*time.Hour) {
					out = append(out, ProactiveEvent{
						Key: key, Level: "info",
						Title: fmt.Sprintf("做T·高抛错过 %s %s", p.Code, fmtPrice(p.Code, plan.SellPrice)),
						Body: fmt.Sprintf("今日最高 %s 曾冲到高抛价 %s，现价 %s 已回落%s；这轮没挂单卖出就错过了，不建议现价追卖。",
							fmtPrice(p.Code, q.High), fmtPrice(p.Code, plan.SellPrice), fmtPrice(p.Code, q.Price), belowBuyNote(plan, q.Price)),
						Advice: fmt.Sprintf("想再做可挂 %s 的限价卖单等回抽，或等下一次冲高提醒（完成一轮后同一天还能再做一轮）。不代下单。", fmtPrice(p.Code, plan.SellPrice)),
					})
				}
			}
			// No open cycle, but a 高抛 alert fired earlier today: if price then
			// falls back to the buy-back level, remind again even when the user
			// sold in the broker without reporting the fill.
			if h, ok := t.getTHint(p.Code); ok && h.Day == day {
				if q.Price < h.LowAfter || h.LowAfter <= 0 {
					h.LowAfter = q.Price
					t.setTHint(p.Code, h)
				}
				hitNow := q.Price <= h.BuyPrice+tk/2
				hitLow := h.LowAfter <= h.BuyPrice+tk/2
				if hitNow || hitLow {
					key := fmt.Sprintf("t:hintbuy:%s:%s", p.Code, h.At.Format("150405"))
					if t.allow(key, 12*time.Hour) {
						t.clearTHint(p.Code)
						est := (h.SellPrice-h.BuyPrice)*float64(h.Qty) - tFee(h.Qty, h.SellPrice, p.Code, "sell", cfg) - tFee(h.Qty, h.BuyPrice, p.Code, "buy", cfg)
						adj := tAdjustedCost(p.Cost, p.Qty, tRealizedForCode(st, p.Code)+est)
						when := fmt.Sprintf("%s 提醒过高抛 %s×%d份", h.At.Format("15:04"), fmtPrice(p.Code, h.SellPrice), h.Qty)
						if !hitNow {
							when = fmt.Sprintf("%s 提醒过高抛 %s×%d份，之后最低 %s 已触及回补价（现价 %s）", h.At.Format("15:04"), fmtPrice(p.Code, h.SellPrice), h.Qty, fmtPrice(p.Code, h.LowAfter), fmtPrice(p.Code, q.Price))
						}
						out = append(out, ProactiveEvent{
							Key: key, Level: "warn",
							Title: fmt.Sprintf("做T·回补提醒 %s %s（高抛后未登记）", p.Code, fmtPrice(p.Code, h.BuyPrice)),
							Body: fmt.Sprintf("%s：若你已在客户端卖出，现在买回 %d 份可锁定价差约 ¥%.2f，摊薄成本 %.4f→%.4f；没卖或已改主意就忽略这条。",
								when, h.Qty, est, p.Cost, adj),
							Advice: fmt.Sprintf("手动挂限价买单 %s×%d份；成交后回我「%s 买回 %d 份 %s」登记台账（也可以先回「%s 卖了 %d 份 价格」补登记）。不代下单。",
								fmtPrice(p.Code, h.BuyPrice), h.Qty, p.Code, h.Qty, fmtPrice(p.Code, h.BuyPrice), p.Code, h.Qty),
						})
					}
				}
			}
			continue
		}

		// An open cycle only needs its sell price and buy-back target; it must
		// still be watched even when today's new plan is not viable.
		t.clearTHint(p.Code)
		lo := t.noteCycleLow(open.ID, q.Price)
		bAtNow := q.Price <= open.BuyPrice+tk/2
		bTouched := bAtNow || lo <= open.BuyPrice+tk/2
		if bTouched {
			key := fmt.Sprintf("t:buy:%s:%s", p.Code, open.ID)
			if t.allow(key, 12*time.Hour) {
				est := (open.SellPrice-open.BuyPrice)*float64(open.Qty) - tFee(open.Qty, open.SellPrice, p.Code, "sell", cfg) - tFee(open.Qty, open.BuyPrice, p.Code, "buy", cfg)
				body := fmt.Sprintf("现价 %s 已到回补价 %s：买回 %d 份（之前 %s 高抛）可锁定价差，预估净赚 ¥%.2f。",
					fmtPrice(p.Code, q.Price), fmtPrice(p.Code, open.BuyPrice), open.Qty, fmtPrice(p.Code, open.SellPrice), est)
				advice := fmt.Sprintf("在东方财富手动挂限价买单 %s×%d份；成交后回我「%s 买回 %d 份 %s」。不代下单。",
					fmtPrice(p.Code, open.BuyPrice), open.Qty, p.Code, open.Qty, fmtPrice(p.Code, open.BuyPrice))
				if !bAtNow {
					body = fmt.Sprintf("高抛后最低 %s 曾触及回补价 %s，现价 %s 已反弹；买回 %d 份（之前 %s 高抛）可锁定价差，按回补价预估净赚 ¥%.2f。",
						fmtPrice(p.Code, lo), fmtPrice(p.Code, open.BuyPrice), fmtPrice(p.Code, q.Price), open.Qty, fmtPrice(p.Code, open.SellPrice), est)
					advice = fmt.Sprintf("还没买回的话可挂 %s 的限价买单等再回落；若尾盘 %s 前一直不回落，就按尾盘提醒决定现价买回还是保留减仓。成交后回我「%s 买回 %d 份 价格」。不代下单。",
						fmtPrice(p.Code, open.BuyPrice), cfg.forceBackAt(), p.Code, open.Qty)
				}
				out = append(out, ProactiveEvent{
					Key: key, Level: "warn",
					Title: fmt.Sprintf("做T·回补到价 %s %s", p.Code, fmtPrice(p.Code, open.BuyPrice)),
					Body: body, Advice: advice,
				})
			}
			continue
		}
		if forceBackReached(now, cfg.forceBackAt()) {
			key := fmt.Sprintf("t:tail:%s:%s", p.Code, open.ID)
			if t.allow(key, 12*time.Hour) {
				diff := (q.Price - open.SellPrice) * float64(open.Qty)
				if diff >= 0 {
					out = append(out, ProactiveEvent{
						Key: key, Level: "warn",
						Title: fmt.Sprintf("做T·尾盘回补提醒 %s", p.Code),
						Body: fmt.Sprintf("高抛 %d 份 @%s 后还没回落到 %s；现价 %s 买回需多付 ¥%.2f（成本反而抬高），或保留减仓、不追高。",
							open.Qty, fmtPrice(p.Code, open.SellPrice), fmtPrice(p.Code, open.BuyPrice), fmtPrice(p.Code, q.Price), diff),
						Advice: "14:57 前决定：按现价买回保份额，或保留减仓不追高；成交后回我「买回 X 份 价格」登记。不代下单。",
					})
				} else {
					out = append(out, ProactiveEvent{
						Key: key, Level: "info",
						Title: fmt.Sprintf("做T·尾盘回补提醒 %s", p.Code),
						Body: fmt.Sprintf("现价 %s 已低于高抛价 %s，买回 %d 份仍净赚约 ¥%.2f；不回补就是保留减仓。",
							fmtPrice(p.Code, q.Price), fmtPrice(p.Code, open.SellPrice), open.Qty, -diff),
						Advice: "14:57 前按现价买回并回我「买回 X 份 价格」，或明确保留减仓。不代下单。",
					})
				}
			}
		}
	}
	t.tMu.Lock()
	t.tPlans = plans
	t.tPlansAt = now
	t.tMu.Unlock()
	return out
}

// reloadTState refreshes the in-memory ledger from disk (after a fill command).
func (t *emTracker) reloadTState() TState {
	t.tMu.Lock()
	defer t.tMu.Unlock()
	t.tState = loadTState()
	return t.tState
}

func (t *emTracker) tPlanCache() map[string]TPlan {
	t.tMu.Lock()
	defer t.tMu.Unlock()
	out := make(map[string]TPlan, len(t.tPlans))
	for k, v := range t.tPlans {
		out[k] = v
	}
	return out
}

func (t *emTracker) tStateCopy() TState {
	t.tMu.Lock()
	defer t.tMu.Unlock()
	st := t.tState
	st.Cycles = append([]TCycle(nil), t.tState.Cycles...)
	return st
}

// tOverviewLines is the compact 做T block shown in the expanded panel.
func (t *emTracker) tOverviewLines(book EMPositionBook) []string {
	if t == nil || len(book.Positions) == 0 {
		return nil
	}
	plans := t.tPlanCache()
	st := t.tStateCopy()
	var out []string
	for _, p := range book.Positions {
		plan, ok := plans[p.Code]
		if !ok || !plan.OK {
			continue
		}
		projected := tAdjustedCost(p.Cost, p.Qty, tRealizedForCode(st, p.Code)+plan.EstProfit)
		line := fmt.Sprintf("做T·%s：高抛 %s / 回补 %s ×%d份（预估+¥%.0f，摊薄成本→%.4f）",
			p.Code, fmtPrice(p.Code, plan.SellPrice), fmtPrice(p.Code, plan.BuyPrice), plan.Qty, plan.EstProfit, projected)
		if open := openTCycle(st, p.Code); open != nil {
			line = fmt.Sprintf("做T·%s：已高抛 %d 份 @%s，等回补 %s（未回补）",
				p.Code, open.Qty, fmtPrice(p.Code, open.SellPrice), fmtPrice(p.Code, open.BuyPrice))
		}
		out = append(out, line)
	}
	if st.CumRealized != 0 {
		out = append(out, fmt.Sprintf("做T 累计净收益 %+.2f 元（%d 轮）", st.CumRealized, len(st.Cycles)))
	}
	return out
}

// tPlansForBrief returns today's plans for briefings. Before the open (or
// right after a restart) the per-tick cache is empty or yesterday's, so it
// recomputes from cached quotes, falling back to a live Tencent fetch.
func (t *emTracker) tPlansForBrief(book EMPositionBook) map[string]TPlan {
	now := time.Now()
	t.tMu.Lock()
	plans := make(map[string]TPlan, len(t.tPlans))
	for k, v := range t.tPlans {
		plans[k] = v
	}
	fresh := !t.tPlansAt.IsZero() && now.Sub(t.tPlansAt) < 10*time.Minute && len(plans) >= len(book.Positions)
	t.tMu.Unlock()
	if fresh {
		return plans
	}
	t.mu.Lock()
	qAt := t.quotesAt
	qs := map[string]Quote{}
	for _, p := range book.Positions {
		if q, ok := t.quotes[p.Code]; ok && q.Price > 0 {
			qs[p.Code] = q
		}
	}
	t.mu.Unlock()
	needFetch := qAt.IsZero() || now.Sub(qAt) > 3*time.Minute || len(qs) < len(book.Positions)
	if needFetch {
		var wg sync.WaitGroup
		var mu sync.Mutex
		for _, p := range book.Positions {
			if q, ok := qs[p.Code]; ok && q.Price > 0 {
				continue
			}
			wg.Add(1)
			go func(code string) {
				defer wg.Done()
				if q, err := fetchQuote(code); err == nil && q.Price > 0 {
					mu.Lock()
					qs[code] = q
					mu.Unlock()
				}
			}(p.Code)
		}
		wg.Wait()
	}
	if len(qs) == 0 {
		return plans
	}
	freshPlans := t.buildTPlans(book, qs, now)
	if len(freshPlans) == 0 {
		return plans
	}
	t.tMu.Lock()
	t.tPlans = freshPlans
	t.tPlansAt = now
	t.tMu.Unlock()
	return freshPlans
}

// tBriefLine is appended to the premarket / midday / close daily briefings.
func (t *emTracker) tBriefLine(book EMPositionBook) string {
	if t == nil || len(book.Positions) == 0 {
		return ""
	}
	plans := t.tPlansForBrief(book)
	st := t.tStateCopy()
	var parts []string
	for _, p := range book.Positions {
		if open := openTCycle(st, p.Code); open != nil {
			parts = append(parts, fmt.Sprintf("%s 已高抛 %d 份 @%s，待回补 %s（尾盘 14:45 前未回落就提醒）",
				p.Code, open.Qty, fmtPrice(p.Code, open.SellPrice), fmtPrice(p.Code, open.BuyPrice)))
			continue
		}
		plan, ok := plans[p.Code]
		if !ok || !plan.OK {
			continue
		}
		parts = append(parts, fmt.Sprintf("%s 做T：高抛 %s / 回补 %s ×%d份（预估+¥%.0f，成本→%.4f）",
			p.Code, fmtPrice(p.Code, plan.SellPrice), fmtPrice(p.Code, plan.BuyPrice), plan.Qty, plan.EstProfit, plan.CostAfter))
	}
	if len(parts) == 0 {
		return ""
	}
	s := " 做T（先卖后买降成本）：" + strings.Join(parts, "；") + "。"
	if st.CumRealized != 0 {
		s += fmt.Sprintf(" 累计净赚 %+.2f 元。", st.CumRealized)
	}
	return s
}

// tPromptBlock feeds the LLM context with today's plan and ledger.
func (a *Assistant) tPromptBlock() string {
	if a.em == nil {
		return ""
	}
	book, ok := a.realBook()
	if !ok || len(book.Positions) == 0 {
		return ""
	}
	var sb strings.Builder
	sb.WriteString("\n\n【实盘做T（高抛低吸·降成本，只读提醒，不代下单）】\n")
	plans := a.em.tPlanCache()
	st := a.em.tStateCopy()
	for _, p := range book.Positions {
		if plan, ok := plans[p.Code]; ok && plan.OK {
			adj := tAdjustedCost(p.Cost, p.Qty, tRealizedForCode(st, p.Code))
			fmt.Fprintf(&sb, "%s %s 成本 %.4f 现价 %.3f 摊薄成本 %.4f｜今日区间 低 P25 %.3f / P50 %.3f / P75 %.3f，高 P50 %.3f / P75 %.3f（%s）｜做T：高抛 %s→回补 %s ×%d份，预估净赚 ¥%.2f\n",
				p.Code, p.Name, p.Cost, p.Price, adj,
				plan.Bands.LowPx[0.25], plan.Bands.LowPx[0.5], plan.Bands.LowPx[0.75],
				plan.Bands.HighPx[0.5], plan.Bands.HighPx[0.75], plan.Source,
				fmtPrice(p.Code, plan.SellPrice), fmtPrice(p.Code, plan.BuyPrice), plan.Qty, plan.EstProfit)
		} else if !ok {
			fmt.Fprintf(&sb, "%s %s 暂无做T计划（%s）\n", p.Code, p.Name, plan.Note)
		}
		if open := openTCycle(st, p.Code); open != nil {
			fmt.Fprintf(&sb, "  进行中：已高抛 %d 份 @%.3f，回补价 %.3f，尚未回补\n", open.Qty, open.SellPrice, open.BuyPrice)
		}
	}
	fmt.Fprintf(&sb, "累计做T净收益 %+.2f 元（%d 轮）。口径：只做先卖后买（可用资金不足），高抛价=今日高点P75、回补价=低点P75与最小价差取低者；价差须覆盖双边佣金(最低5元)+印花税+目标利润；14:45 未回落提醒用户按现价买回保份额或保留减仓。用户回报成交（如「588780 卖了 5400 份 0.676」）时调用本地规则登记，不编造成交、不代下单。\n", st.CumRealized, len(st.Cycles))
	return sb.String()
}

// ---------------------------------------------------------------------------
// 问答指令：做T计划 / 台账 / 登记成交 / 取消
// ---------------------------------------------------------------------------

var (
	tQtyRe   = regexp.MustCompile(`(\d+)\s*(?:份|股)`)
	tPriceRe = regexp.MustCompile(`(\d+\.\d{2,3})`)
)

// parseTFill extracts (code, side, qty, price) from a user fill report such as
// 「588780 卖了 5400 份 0.676」 or 「588780 买回 5400 份 0.668」.
func parseTFill(q string) (code, side string, qty int, price float64, ok bool) {
	code = codePattern.FindString(q)
	if code == "" {
		return
	}
	lower := strings.ToLower(q)
	sell := queryHas(lower, "卖", "高抛", "出了")
	buy := queryHas(lower, "买回", "回补", "接回", "买进", "买")
	if sell == buy {
		return "", "", 0, 0, false
	}
	side = "sell"
	if buy && !queryHas(lower, "卖", "高抛") {
		side = "buy"
	}
	if m := tQtyRe.FindStringSubmatch(q); len(m) > 1 {
		qty, _ = strconv.Atoi(m[1])
	}
	// price: prefer the decimal number that is not the code; ignore qty-like ints
	for _, m := range tPriceRe.FindAllStringSubmatch(q, -1) {
		if len(m) < 2 || m[1] == code {
			continue
		}
		if v, err := strconv.ParseFloat(m[1], 64); err == nil && v > 0 {
			price = v
		}
	}
	ok = qty > 0 && price > 0
	if !ok {
		return code, side, qty, price, false
	}
	return
}

func findEMPos(book EMPositionBook, code string) (EMPosition, bool) {
	for _, p := range book.Positions {
		if p.Code == code {
			return p, true
		}
	}
	return EMPosition{}, false
}

// tryTCommand handles 做T plans, fill reports and ledger questions.
func (a *Assistant) tryTCommand(q string) (string, bool) {
	lower := strings.ToLower(q)
	if mentionsPaper(q) {
		return "", false
	}
	if a.em == nil {
		return "", false
	}
	isT := queryHas(lower, "做t", "高抛低吸", "高抛", "低吸", "回补", "摊薄", "降成本", "降低成本", "降低持仓成本", "降本", "做t计划", "t+0", "t0")
	// 登记成交（卖出 / 买回）优先于关键词闸门：用户可能只说「588780 卖了 5400 份 0.676」。
	fillCode, fillSide, fillQty, fillPrice, filled := parseTFill(q)
	if !isT && !filled {
		return "", false
	}
	book, ok := a.realBook()
	if !ok || len(book.Positions) == 0 {
		return "", false
	}
	if filled && !strings.HasPrefix(lower, "取消") && !queryHas(lower, "撤销") {
		return a.recordTFill(book, fillCode, fillSide, fillQty, fillPrice)
	}

	// 2) 取消做T
	if queryHas(lower, "取消", "撤销", "作废") {
		code := codePattern.FindString(q)
		return a.cancelTCycle(book, code), true
	}

	// 3) 台账 / 记录
	if queryHas(lower, "记录", "台账", "历史", "几轮", "赚了多", "累计", "进度") {
		return a.tLedgerText(book), true
	}

	// 4) 默认：今日做T计划
	return a.tPlanText(book), true
}

func (a *Assistant) recordTFill(book EMPositionBook, code, side string, qty int, price float64) (string, bool) {
	pos, found := findEMPos(book, code)
	if !found {
		return fmt.Sprintf("实盘持仓里没有 %s，检查一下代码～", code), true
	}
	now := time.Now()
	st := a.em.reloadTState()
	nextSt, msg, err := applyTFill(st, side, code, pos.Name, qty, price, pos.Cost, pos.Qty, now, a.em.tCfg)
	if err != nil {
		// 卖出登记时若已有进行中的单，或买回找不到记录：直接说明
		return "登记没成功：" + err.Error(), true
	}
	saveTState(nextSt)
	a.em.reloadTState()
	return msg, true
}

func (a *Assistant) cancelTCycle(book EMPositionBook, code string) string {
	if code == "" {
		return "要取消哪只？带上代码，例如「取消做T 588780」。"
	}
	st := a.em.reloadTState()
	for i := len(st.Cycles) - 1; i >= 0; i-- {
		c := &st.Cycles[i]
		if c.Code == code && c.Status == "open" {
			c.Status = "cancelled"
			c.BuyAt = time.Now()
			st.UpdatedAt = time.Now()
			saveTState(st)
			a.em.reloadTState()
			return fmt.Sprintf("已取消 %s 的高抛记录（%d 份 @%.3f）。如果实际已经卖掉了，请重新登记一次，不然台账会少一笔。", code, c.Qty, c.SellPrice)
		}
	}
	return fmt.Sprintf("%s 没有进行中的做T记录。", code)
}

func (a *Assistant) tPlanText(book EMPositionBook) string {
	now := time.Now()
	plans := book.Positions
	var lines []string
	lines = append(lines, fmt.Sprintf("做T计划（%s · 只做先卖后买的反向T，小助理只提醒不代下单）", now.Format("2006-01-02 15:04")))

	cfg := a.em.tCfg
	qs := map[string]Quote{}
	for _, p := range plans {
		if q, err := fetchQuote(p.Code); err == nil && q.Price > 0 {
			qs[p.Code] = q
		}
	}
	// 也把最新报价并入 tracker 缓存，让面板和提示词同步
	if len(qs) > 0 && a.em != nil {
		a.em.mergeQuotes(qs, now)
	}
	tPlans := a.em.buildTPlans(book, qs, now)
	st := a.em.tStateCopy()
	for _, p := range book.Positions {
		q := qs[p.Code]
		plan, ok := tPlans[p.Code]
		adj := tAdjustedCost(p.Cost, p.Qty, tRealizedForCode(st, p.Code))
		lines = append(lines, fmt.Sprintf("· %s %s %d份 成本 %.4f 现价 %s（%+.2f%%） 可用 %d%s",
			p.Code, p.Name, p.Qty, p.Cost, fmtPrice(p.Code, q.Price), p.PnLPct, p.Avail, availNote(plan)))
		if !ok || !plan.OK {
			if ok && plan.Note != "" {
				lines = append(lines, "  "+plan.Note)
			} else {
				lines = append(lines, "  暂无计划（缺行情/持仓）")
			}
			continue
		}
		b := plan.Bands
		lines = append(lines, fmt.Sprintf("  今日概率区间：低点 P25 %s / P50 %s / P75 %s；高点 P50 %s / P75 %s（%d 日历史分位 × 剩余时间 %.0f%%）",
			fmtPrice(p.Code, b.LowPx[0.25]), fmtPrice(p.Code, b.LowPx[0.5]), fmtPrice(p.Code, b.LowPx[0.75]),
			fmtPrice(p.Code, b.HighPx[0.5]), fmtPrice(p.Code, b.HighPx[0.75]), b.HistDays, b.TimeLeft*100))
		lines = append(lines, fmt.Sprintf("  → 高抛 %s 卖 %d 份，回补 %s 买回 %d 份（价差 %.2f%%）",
			fmtPrice(p.Code, plan.SellPrice), plan.Qty, fmtPrice(p.Code, plan.BuyPrice), plan.Qty, plan.SpreadPct))
		lines = append(lines, fmt.Sprintf("  → 预估净赚 ¥%.2f（双边费用 ¥%.2f），摊薄成本 %.4f → %.4f",
			plan.EstProfit, plan.FeeBoth, p.Cost, plan.CostAfter))
		if open := openTCycle(st, p.Code); open != nil {
			lines = append(lines, fmt.Sprintf("  进行中：已高抛 %d 份 @%s，等回补 %s", open.Qty, fmtPrice(p.Code, open.SellPrice), fmtPrice(p.Code, open.BuyPrice)))
		}
		if math.Abs(adj-p.Cost) > 0.00005 {
			lines = append(lines, fmt.Sprintf("  累计做T后摊薄成本 %.4f（原 %.4f）", adj, p.Cost))
		}
	}
	lines = append(lines, fmt.Sprintf("规则：价差至少覆盖双边佣金（万%.1f，最低%.0f元）+印花税+%.1f%%目标利润，最少 %.1f%%；尾盘 %s 未回落就提醒你按现价买回保份额或保留减仓。可用资金 ¥%.2f，所以只做先卖后买。",
		cfg.commRate()*10000, cfg.minComm(), cfg.targetProfit(), cfg.minSpread(), cfg.forceBackAt(), book.Cash))
	lines = append(lines, "成交后回我一句，例如「588780 卖了 5400 份 0.676」「588780 买回 5400 份 0.668」，我就记账并更新摊薄成本。")
	return strings.Join(lines, "\n")
}

func availNote(plan TPlan) string {
	if plan.AvailInferred {
		return "（OCR 可用数读为 0，暂按全部可卖估算，下单前以客户端为准）"
	}
	return ""
}

func (a *Assistant) tLedgerText(book EMPositionBook) string {
	st := a.em.tStateCopy()
	var lines []string
	lines = append(lines, fmt.Sprintf("做T台账：累计净收益 %+.2f 元，共 %d 轮", st.CumRealized, len(st.Cycles)))
	if len(st.Cycles) == 0 {
		lines = append(lines, "还没有登记过做T成交。先看「做T计划」，在东方财富手动高抛/回补后回我一句就登记。")
	}
	for i := len(st.Cycles) - 1; i >= 0 && i >= len(st.Cycles)-8; i-- {
		c := st.Cycles[i]
		switch c.Status {
		case "open":
			lines = append(lines, fmt.Sprintf("· %s %s 高抛 %d 份 @%s（%s），未回补，回补价 %s", c.Day, c.Code, c.Qty, fmtPrice(c.Code, c.SellPrice), c.SellAt.Format("15:04"), fmtPrice(c.Code, c.BuyPrice)))
		case "done":
			q := c.ClosedQty
			if q <= 0 {
				q = c.QtyTotal
			}
			lines = append(lines, fmt.Sprintf("· %s %s 高抛 %s → 回补 %s ×%d份，净收益 %+.2f 元", c.Day, c.Code, fmtPrice(c.Code, c.SellPrice), fmtPrice(c.Code, c.BuyPrice), q, c.Realized))
		case "cancelled":
			lines = append(lines, fmt.Sprintf("· %s %s 已取消（原高抛 %d 份 @%s）", c.Day, c.Code, c.Qty, fmtPrice(c.Code, c.SellPrice)))
		}
	}
	for _, p := range book.Positions {
		adj := tAdjustedCost(p.Cost, p.Qty, tRealizedForCode(st, p.Code))
		if math.Abs(adj-p.Cost) > 0.00005 {
			lines = append(lines, fmt.Sprintf("%s 摊薄成本 %.4f（原成本 %.4f，做T已降 %.4f）", p.Code, adj, p.Cost, p.Cost-adj))
		}
	}
	return strings.Join(lines, "\n")
}

// mergeQuotes updates the cached live quotes and re-evaluates plans so the
// panel/prompt reflect the freshest price after an on-demand plan query.
func (t *emTracker) mergeQuotes(qs map[string]Quote, now time.Time) {
	t.mu.Lock()
	if t.quotes == nil {
		t.quotes = map[string]Quote{}
	}
	for c, q := range qs {
		t.quotes[c] = q
	}
	t.quotesAt = now
	if t.hasBook {
		t.live = t.book.withQuotes(t.quotes, now)
		t.hasLive = true
	}
	book := t.live
	t.mu.Unlock()
	plans := t.buildTPlans(book, qs, now)
	t.tMu.Lock()
	if t.tPlans == nil {
		t.tPlans = map[string]TPlan{}
	}
	for k, v := range plans {
		t.tPlans[k] = v
	}
	t.tPlansAt = now
	t.tMu.Unlock()
}

// ensure sync imported for future use
var _ = sync.Mutex{}
