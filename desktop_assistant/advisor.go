package main

import (
	"fmt"
	"math"
	"strings"
	"time"
)

// klineBar mirrors /api/v1/sector/kline bars. Read-only market data.
type klineBar struct {
	Date   string  `json:"date"`
	Open   float64 `json:"open"`
	High   float64 `json:"high"`
	Low    float64 `json:"low"`
	Close  float64 `json:"close"`
	Volume float64 `json:"volume"`
	Pct    float64 `json:"pct"`
	MA5    float64 `json:"ma5"`
	MA10   float64 `json:"ma10"`
	MA20   float64 `json:"ma20"`
	MA60   float64 `json:"ma60"`
	Name   string  `json:"name"`
}

type klineData struct {
	Code string     `json:"code"`
	Name string     `json:"name"`
	Bars []klineBar `json:"bars"`
}

func (c *apiClient) fetchKline(code string, days int) (klineData, error) {
	var d klineData
	err := c.get(fmt.Sprintf("/api/v1/sector/kline?code=%s&days=%d", code, days), &d)
	return d, err
}

type techStats struct {
	N       int
	Close   float64
	MA5     float64
	MA10    float64
	MA20    float64
	MA60    float64
	High20  float64
	Low20   float64
	Pos20   float64 // close position within the 20-day range, 0..100
	AvgAmp  float64 // average daily amplitude over 20 days, %
	VolRatio float64
	Trend   string
	Chg20   float64
}

func avg(vals []float64) float64 {
	if len(vals) == 0 {
		return 0
	}
	var s float64
	for _, v := range vals {
		s += v
	}
	return s / float64(len(vals))
}

// computeTech derives trend, range and volume stats from daily bars.
func computeTech(bars []klineBar) (techStats, bool) {
	n := len(bars)
	if n < 6 {
		return techStats{}, false
	}
	last := bars[n-1]
	if last.Close <= 0 {
		return techStats{}, false
	}
	st := techStats{N: n, Close: last.Close}
	start := n - 20
	if start < 0 {
		start = 0
	}
	st.High20, st.Low20 = 0, math.MaxFloat64
	var ampSum float64
	ampCnt := 0
	for i := start; i < n; i++ {
		b := bars[i]
		if b.High > st.High20 {
			st.High20 = b.High
		}
		if b.Low > 0 && b.Low < st.Low20 {
			st.Low20 = b.Low
		}
		if i > 0 && bars[i-1].Close > 0 {
			ampSum += (b.High - b.Low) / bars[i-1].Close * 100
			ampCnt++
		}
	}
	if st.Low20 == math.MaxFloat64 {
		st.Low20 = 0
	}
	if ampCnt > 0 {
		st.AvgAmp = ampSum / float64(ampCnt)
	}
	if st.High20 > st.Low20 {
		st.Pos20 = (last.Close - st.Low20) / (st.High20 - st.Low20) * 100
		if st.Pos20 < 0 {
			st.Pos20 = 0
		}
		if st.Pos20 > 100 {
			st.Pos20 = 100
		}
	} else {
		st.Pos20 = 50
	}
	if start < n-1 && bars[start].Close > 0 {
		st.Chg20 = (last.Close/bars[start].Close - 1) * 100
	}

	st.MA5, st.MA10, st.MA20, st.MA60 = last.MA5, last.MA10, last.MA20, last.MA60
	if st.MA5 <= 0 {
		st.MA5 = avgCloses(bars[maxInt(0, n-5):])
	}
	if st.MA10 <= 0 {
		st.MA10 = avgCloses(bars[maxInt(0, n-10):])
	}
	if st.MA20 <= 0 {
		st.MA20 = avgCloses(bars[maxInt(0, n-20):])
	}
	if st.MA60 <= 0 {
		st.MA60 = avgCloses(bars)
	}

	// Volume ratio: today's volume vs previous 5-day average.
	var prev []float64
	for i := n - 6; i < n-1; i++ {
		if i >= 0 {
			prev = append(prev, bars[i].Volume)
		}
	}
	if pv := avg(prev); pv > 0 {
		st.VolRatio = last.Volume / pv
	}

	switch {
	case st.MA5 > 0 && st.MA10 > 0 && st.MA20 > 0 &&
		last.Close > st.MA5 && st.MA5 > st.MA10 && st.MA10 > st.MA20:
		st.Trend = "多头排列"
	case st.MA5 > 0 && st.MA10 > 0 && st.MA20 > 0 &&
		last.Close < st.MA5 && st.MA5 < st.MA10 && st.MA10 < st.MA20:
		st.Trend = "空头排列"
	case st.MA20 > 0 && last.Close > st.MA20:
		st.Trend = "均线纠缠偏强"
	default:
		st.Trend = "均线纠缠偏弱"
	}
	return st, true
}

func maxInt(a, b int) int {
	if a > b {
		return a
	}
	return b
}

func avgCloses(bars []klineBar) float64 {
	if len(bars) == 0 {
		return 0
	}
	vals := make([]float64, 0, len(bars))
	for _, b := range bars {
		vals = append(vals, b.Close)
	}
	return avg(vals)
}

func volWord(r float64) string {
	switch {
	case r <= 0:
		return "量能数据不足"
	case r >= 1.5:
		return fmt.Sprintf("较5日均量明显放量 %.0f%%", (r-1)*100)
	case r >= 1.1:
		return fmt.Sprintf("较5日均量温和放量 %.0f%%", (r-1)*100)
	case r <= 0.7:
		return fmt.Sprintf("较5日均量明显缩量 %.0f%%", (1-r)*100)
	case r <= 0.9:
		return fmt.Sprintf("较5日均量小幅缩量 %.0f%%", (1-r)*100)
	default:
		return "与5日均量基本持平"
	}
}

var adviceWords = []string{
	"建议", "意见", "分析", "诊断", "点评", "专业", "怎么看", "该不该", "要不要",
	"能不能买", "能买吗", "能不能卖", "能卖吗", "还能拿", "能不能拿", "走势",
	"技术面", "支撑", "压力", "盈亏比", "风险收益", "后市", "前景", "研判", "帮忙看看",
}

func isAdviceQuery(q string) bool {
	t := strings.ToLower(q)
	for _, w := range adviceWords {
		if strings.Contains(t, w) {
			return true
		}
	}
	return false
}

// BuildAdvice produces a structured, read-only professional view: account
// facts, technical stats from daily bars, rule constraints and risk/reward.
// It never fabricates data and never issues order instructions.
func (a *Assistant) BuildAdvice(s *Snapshot, wantCode string) string {
	if s == nil {
		return "我这边暂时没有快照数据，先不瞎猜～"
	}
	realBook, hasReal := a.realBook()
	h := s.State.Holding
	code := strings.TrimSpace(wantCode)

	var (
		isHolding bool
		realHold  bool
		hName     string
		hQty      int
		hCost     float64
		hBuyDate  string
	)
	// Real brokerage holdings are the default target of analysis.
	if hasReal && len(realBook.Positions) > 0 {
		if code == "" {
			best := realBook.Positions[0]
			for _, p := range realBook.Positions[1:] {
				if p.MarketValue > best.MarketValue {
					best = p
				}
			}
			code = best.Code
			realHold, isHolding = true, true
			hName, hQty, hCost = best.Name, best.Qty, best.Cost
		} else {
			for _, p := range realBook.Positions {
				if p.Code == code {
					realHold, isHolding = true, true
					hName, hQty, hCost = p.Name, p.Qty, p.Cost
					break
				}
			}
		}
	} else if code == "" && h.Qty > 0 {
		code = h.Code
	}
	if code == "" {
		if s.Order.Code != "" {
			code = s.Order.Code
		} else if s.Target.Code != "" {
			code = s.Target.Code
		}
	}
	if code == "" {
		return "现在实盘空仓、也没有委托或盯价目标，暂时没有标的可分析。"
	}
	if !hasReal && h.Qty > 0 && code == h.Code {
		isHolding = true
		hName, hQty, hCost, hBuyDate = h.Name, h.Qty, h.CostBasis, h.BuyDate
	}
	if !s.APIOnline && !hasReal {
		return "8010 现在连不上，实时账户和行情都读不到，我先不瞎猜；恢复后马上给你做分析～"
	}

	// Market data (read-only).
	kd, kerr := a.client.fetchKline(code, 60)
	tech, hasTech := computeTech(kd.Bars)
	name := kd.Name
	if name == "" && isHolding {
		name = hName
	}

	price := 0.0
	if s.HasQuote && s.Quote.Code == code && s.Quote.Price > 0 {
		price = s.Quote.Price
	}
	if price <= 0 && realHold {
		for _, p := range realBook.Positions {
			if p.Code == code && p.Price > 0 {
				price = p.Price
			}
		}
	}
	if price <= 0 && hasTech {
		price = tech.Close
	}
	if price <= 0 && isHolding {
		price = hCost
	}

	var b strings.Builder
	title := "个股技术面"
	if isHolding {
		title = "持仓专业分析"
	}
	if realHold {
		title = "实盘持仓专业分析"
	}
	if name != "" {
		fmt.Fprintf(&b, "【%s · %s %s】\n", title, code, name)
	} else {
		fmt.Fprintf(&b, "【%s · %s】\n", title, code)
	}

	idx := 0
	next := func() string {
		switch idx {
		case 0:
			idx++
			return "一"
		case 1:
			idx++
			return "二"
		case 2:
			idx++
			return "三"
		case 3:
			idx++
			return "四"
		default:
			idx++
			return "五"
		}
	}

	stopPct := a.rules.Exit.StopPct
	if stopPct >= 0 {
		stopPct = -0.05
	}
	stopPrice := 0.0
	breakeven := 0.0
	if isHolding && hCost > 0 {
		if !realHold {
			stopPrice = hCost * (1 + stopPct)
		}
		sellPct := a.rules.Cost.SellTotalPct
		if sellPct <= 0 {
			sellPct = 0.001
		}
		breakeven = hCost / (1 - sellPct)
	}

	// 1) Account & position facts
	if isHolding {
		mkt := price * float64(hQty)
		equity, cash := s.State.Cash, s.State.Cash
		acct := "纸面策略账本"
		if realHold {
			equity, cash, acct = realBook.TotalAssets, realBook.Cash, "东方财富实盘"
			if mkt <= 0 {
				mkt = float64(hQty) * hCost
			}
		} else {
			equity = cash + mkt
		}
		weight := 0.0
		if equity > 0 {
			weight = mkt / equity * 100
		}
		fmt.Fprintf(&b, "%s、账户与持仓（%s）\n", next(), acct)
		fmt.Fprintf(&b, "• 总资产 ¥%.2f（可用现金 ¥%.2f + 持仓市值 ¥%.2f），该仓位占比 %.1f%%\n",
			equity, cash, mkt, weight)
		amt, pct := 0.0, 0.0
		if price > 0 && hCost > 0 {
			amt = (price - hCost) * float64(hQty)
			pct = (price/hCost - 1) * 100
		}
		tag := "浮盈"
		if amt < 0 {
			tag = "浮亏"
		}
		fmt.Fprintf(&b, "• 持仓 %d 股，成本 %.3f，现价 %.3f，%s %+.2f 元 (%+.2f%%)\n", hQty, hCost, price, tag, amt, pct)
	} else if price > 0 {
		fmt.Fprintf(&b, "%s、当前状态\n", next())
		chg := ""
		if s.HasQuote && s.Quote.Code == code {
			chg = fmt.Sprintf("，今日涨跌 %+.2f%%", s.Quote.ChangePct)
		}
		fmt.Fprintf(&b, "• %s 现价 %.2f%s；当前未持有该股\n", code, price, chg)
		if s.Order.Code == code {
			fmt.Fprintf(&b, "• 今日委托计划：限价 %.2f 元 × %d 股\n", s.Order.LimitPrice, s.Order.Qty)
		}
	}

	// 2) Technical picture
	if hasTech {
		fmt.Fprintf(&b, "%s、技术面（近 %d 日 K 线）\n", next(), tech.N)
		ma := fmt.Sprintf("MA5 %.2f / MA10 %.2f / MA20 %.2f", tech.MA5, tech.MA10, tech.MA20)
		if tech.MA60 > 0 && tech.N >= 60 {
			ma += fmt.Sprintf(" / MA60 %.2f", tech.MA60)
		}
		fmt.Fprintf(&b, "• 趋势：%s；收盘 %.2f，%s\n", tech.Trend, tech.Close, ma)
		fmt.Fprintf(&b, "• 近20日区间 %.2f ~ %.2f（现价位于 %.0f%% 分位），20日涨幅 %+.2f%%，日均振幅 %.2f%%\n",
			tech.Low20, tech.High20, tech.Pos20, tech.Chg20, tech.AvgAmp)
		fmt.Fprintf(&b, "• 量能：%s（量比 %.2f）\n", volWord(tech.VolRatio), tech.VolRatio)
	} else if kerr != nil {
		fmt.Fprintf(&b, "%s、技术面\n• 日 K 数据暂时取不到（%s），本次只给账户与规则部分，不编造技术指标\n", next(), trimErr(kerr))
	} else {
		fmt.Fprintf(&b, "%s、技术面\n• 日 K 历史不足（仅 %d 根），算不出稳定的均线与区间\n", next(), len(kd.Bars))
	}

	// 3) Rules & risk/reward (holding only)
	if isHolding && price > 0 && hCost > 0 {
		if realHold {
			fmt.Fprintf(&b, "%s、实盘回本纪律与风险收益\n", next())
			fmt.Fprintf(&b, "• 回本价 %.3f（成本，含卖出手续费保本约 %.3f）；现价 %.3f ", hCost, breakeven, price)
			if price >= breakeven {
				fmt.Fprintf(&b, "已在含费保本价上方 %.2f%%\n", (price/breakeven-1)*100)
			} else {
				fmt.Fprintf(&b, "距含费保本价还差 +%.2f%%\n", (breakeven/price-1)*100)
			}
			fmt.Fprintf(&b, "• 实盘口径（real_account_holdings.json）：回到成本价附近减亏了结、不割肉；不套用纸面策略的 %.0f%% 止损\n", -stopPct*100)
			if hasTech && tech.High20 > price {
				fmt.Fprintf(&b, "• 区间参考：上方至20日高点 %.2f（+%.2f%%）；下方至20日低点 %.2f（%.2f%%）\n",
					tech.High20, (tech.High20/price-1)*100, tech.Low20, (tech.Low20/price-1)*100)
			}
		} else {
			fmt.Fprintf(&b, "%s、规则约束与风险收益（真源 %s / %s）\n", next(), a.rules.Version, a.rules.Revision)
			fmt.Fprintf(&b, "• 止损价 %.2f（%.0f%%），距现价 %+.2f%%；保本价 %.2f（含卖出费用）",
				stopPrice, stopPct*100, (stopPrice/price-1)*100, breakeven)
			if price >= breakeven {
				fmt.Fprintf(&b, "，现价已在保本价之上 %.2f%%\n", (price/breakeven-1)*100)
			} else {
				fmt.Fprintf(&b, "，回本还需 +%.2f%%\n", (breakeven/price-1)*100)
			}
			if hasTech && tech.High20 > price && stopPrice < price {
				up := (tech.High20/price - 1) * 100
				down := (1 - stopPrice/price) * 100
				if down > 0 {
					fmt.Fprintf(&b, "• 风险收益：向上至20日高点空间 +%.2f%%，向下至止损空间 -%.2f%%，盈亏比 %.2f（收益/风险）\n",
						up, down, up/down)
				}
			}
			if hBuyDate != "" {
				if bd, err := time.ParseInLocation("2006-01-02", hBuyDate[:minInt(10, len(hBuyDate))], time.Local); err == nil {
					days := int(time.Since(bd).Hours() / 24)
					if days == 0 {
						fmt.Fprintf(&b, "• 持仓：%s 买入（今日），A 股 T+1，下一交易日起才进入出场监测；上限 %d 个交易日\n",
							hBuyDate[:minInt(10, len(hBuyDate))], a.rules.Exit.MaxHoldTradingDays)
					} else {
						fmt.Fprintf(&b, "• 持仓：%s 买入，已过 %d 个自然日；上限 %d 个交易日\n",
							hBuyDate[:minInt(10, len(hBuyDate))], days, a.rules.Exit.MaxHoldTradingDays)
					}
				}
			}
		}
	}

	// 4) News backdrop
	if s.News.Day != "" {
		c := s.News.Counts
		stale := ""
		if s.News.Stale > 0 {
			stale = fmt.Sprintf("，滞后 %d 天", s.News.Stale)
		}
		fmt.Fprintf(&b, "%s、消息面环境（%s%s）\n• 利好 %d / 利空 %d / 风险 %d / 关注 %d（全市场汇总口径）\n",
			next(), s.News.Day, stale, c.Bullish, c.Bearish, c.Risk, c.Watch)
	}

	// Conclusion: strictly descriptive + rule-based, never an order instruction.
	var s2 []string
	if isHolding && price > 0 && hCost > 0 {
		if realHold {
			if price >= breakeven {
				s2 = append(s2, fmt.Sprintf("现价 %.3f 已回到含费保本价 %.3f 上方，按实盘回本纪律可考虑减亏了结（不割肉）", price, breakeven))
			} else {
				s2 = append(s2, fmt.Sprintf("现价 %.3f 距含费保本价 %.3f 还差 +%.2f%%，实盘口径为回本减亏、不割肉，等待回归成本附近", price, breakeven, (breakeven/price-1)*100))
			}
		} else {
			switch {
			case price <= stopPrice:
				s2 = append(s2, fmt.Sprintf("现价 %.2f 已触及止损线 %.2f，按现行口径应执行止损流程（先挂触发现价×1.005 限价单，14:57 未触及按现价兜底，不跨日）", price, stopPrice))
			case price >= breakeven:
				s2 = append(s2, fmt.Sprintf("现价 %.2f 高于保本价 %.2f，按现行口径盘中可分批止盈，具体档位与股数由盯盘目标价决定", price, breakeven))
			default:
				s2 = append(s2, fmt.Sprintf("现价 %.2f 在止损线与保本价之间，距止损 %.2f%%，按现行口径继续持有观察，跌破止损再按 -5%% 流程处理", price, (1-stopPrice/price)*100))
			}
			if hBuyDate != "" && strings.HasPrefix(hBuyDate, time.Now().Format("2006-01-02")) {
				s2 = append(s2, "买入当日受 T+1 限制不可卖出，明日起才开始盯出场")
			}
		}
	}
	if hasTech {
		s2 = append(s2, fmt.Sprintf("技术面%s，位于近20日区间 %.0f%% 分位，量能%s", tech.Trend, tech.Pos20, volWord(tech.VolRatio)))
	}
	if len(s2) > 0 {
		fmt.Fprintf(&b, "结论：%s。\n", strings.Join(s2, "；"))
	}
	b.WriteString("（以上为按现行真源规则与公开行情做的量化参考，不构成投资建议；下单由主流程执行，我不会代你交易。）")
	return b.String()
}

func minInt(a, b int) int {
	if a < b {
		return a
	}
	return b
}

func trimErr(err error) string {
	s := err.Error()
	if len(s) > 60 {
		s = s[:60]
	}
	return s
}
