package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"math"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"
)

// The console's 持仓页 reads the SelectStock database (holdings table), which
// is a completely different store from em_positions.json. After every OCR
// refresh we reconcile that table with the real EastMoney account so the
// console shows what the brokerage actually holds: new codes are created,
// quantity/cost changes are updated, and rows that no longer exist in the
// real account are removed. The paper book (data/paper_book/state.json) is
// never touched.

type dbHolding struct {
	ID                string  `json:"id"`
	Code              string  `json:"code"`
	Name              string  `json:"name"`
	Quantity          int     `json:"quantity"`
	CostPrice         float64 `json:"cost_price"`
	Enabled           bool    `json:"enabled"`
	DerivedFromTrades bool    `json:"derived_from_trades"`
}

type holdingCreate struct {
	Code              string  `json:"code"`
	Name              string  `json:"name"`
	Quantity          int     `json:"quantity"`
	CostPrice         float64 `json:"cost_price"`
	Enabled           bool    `json:"enabled"`
	DerivedFromTrades bool    `json:"derived_from_trades"`
}

type holdingUpdate struct {
	Name              *string  `json:"name,omitempty"`
	Quantity          *int     `json:"quantity,omitempty"`
	CostPrice         *float64 `json:"cost_price,omitempty"`
	Enabled           *bool    `json:"enabled,omitempty"`
	DerivedFromTrades *bool    `json:"derived_from_trades,omitempty"`
}

// syncResult summarizes one reconciliation pass against the console DB.
type syncResult struct {
	Added   int
	Updated int
	Removed int
	Total   int
	Changes []string
}

func (r syncResult) changed() bool { return r.Added+r.Updated+r.Removed > 0 }

func (r syncResult) String() string {
	return fmt.Sprintf("新增 %d、更新 %d、移除 %d，数据库现有 %d 只", r.Added, r.Updated, r.Removed, r.Total)
}

func round4(v float64) float64 { return math.Round(v*10000) / 10000 }

func entryCost(v float64) float64 { return round4(v) }

// syncNameFn resolves a full display name for a code; tests may stub it.
var syncNameFn = displayStockName

// displayStockName prefers the exchange's full security name (Tencent quote,
// GBK decoded) because OCR may truncate long names like 科创芯片设计ETF.
func displayStockName(code, fallback string) string {
	if q, err := fetchQuote(code); err == nil && strings.TrimSpace(q.Name) != "" {
		return strings.TrimSpace(q.Name)
	}
	return fallback
}

func boolPtr(v bool) *bool { return &v }

func absFloat(v float64) float64 {
	if v < 0 {
		return -v
	}
	return v
}

// syncToDB reconciles the API holdings list with the given OCR book.
func (t *emTracker) syncToDB(book EMPositionBook) (syncResult, error) {
	var res syncResult
	if t.client == nil {
		return res, errors.New("未配置 SelectStock API 客户端")
	}
	// Refuse to wipe the DB from a broken OCR snapshot: an account with no
	// positions still reports positive total assets (cash).
	if len(book.Positions) == 0 && book.TotalAssets <= 0 {
		return res, errors.New("持仓快照为空且总资产为 0，拒绝覆盖数据库持仓")
	}
	want := map[string]EMPosition{}
	var codes []string
	for _, p := range book.Positions {
		if p.Code == "" || p.Qty <= 0 {
			continue
		}
		want[p.Code] = p
		codes = append(codes, p.Code)
	}
	sort.Strings(codes)

	var existing []dbHolding
	if err := t.client.doJSON(http.MethodGet, "/api/v1/holdings", nil, &existing); err != nil {
		return res, fmt.Errorf("读取数据库持仓失败：%w", err)
	}
	have := map[string]dbHolding{}
	for _, h := range existing {
		have[h.Code] = h
	}

	for _, c := range codes {
		p := want[c]
		name := syncNameFn(c, p.Name)
		if name == "" {
			name = p.Name
		}
		if old, ok := have[c]; ok {
			upd := holdingUpdate{}
			if old.Name != name && name != "" {
				upd.Name = &name
			}
			if old.Quantity != p.Qty {
				q := p.Qty
				upd.Quantity = &q
			}
			cost := round4(p.Cost)
			if cost <= 0 {
				cost = old.CostPrice
			}
			if cost > 0 && absFloat(old.CostPrice-cost) > 1e-6 {
				upd.CostPrice = &cost
			}
			if !old.Enabled {
				upd.Enabled = boolPtr(true)
			}
			if old.DerivedFromTrades {
				upd.DerivedFromTrades = boolPtr(false)
			}
			// Nothing to change only when every field already matches.
			if upd.Name == nil && upd.Quantity == nil && upd.CostPrice == nil && upd.Enabled == nil && upd.DerivedFromTrades == nil {
				continue
			}
			if err := t.client.doJSON(http.MethodPut, "/api/v1/holdings/"+old.ID, upd, nil); err != nil {
				return res, fmt.Errorf("更新持仓 %s 失败：%w", c, err)
			}
			res.Updated++
			res.Changes = append(res.Changes, fmt.Sprintf("更新 %s %s → %d 股 / 成本 %.4f", c, name, p.Qty, pickCost(cost, old.CostPrice)))
			continue
		}
		cost := round4(p.Cost)
		if cost <= 0 {
			cost = round4(p.Price)
		}
		body := holdingCreate{Code: c, Name: name, Quantity: p.Qty, CostPrice: cost, Enabled: true, DerivedFromTrades: false}
		if err := t.client.doJSON(http.MethodPost, "/api/v1/holdings", body, nil); err != nil {
			return res, fmt.Errorf("新增持仓 %s 失败：%w", c, err)
		}
		res.Added++
		res.Changes = append(res.Changes, fmt.Sprintf("新增 %s %s %d 股 / 成本 %.4f", c, name, p.Qty, cost))
	}
	for _, old := range existing {
		if _, keep := want[old.Code]; keep {
			continue
		}
		if err := t.client.doJSON(http.MethodDelete, "/api/v1/holdings/"+old.ID, nil, nil); err != nil {
			return res, fmt.Errorf("移除旧持仓 %s 失败：%w", old.Code, err)
		}
		res.Removed++
		res.Changes = append(res.Changes, fmt.Sprintf("移除 %s %s（实盘已无此持仓）", old.Code, old.Name))
	}
	res.Total = len(codes)
	return res, nil
}

func pickCost(primary, fallback float64) float64 {
	if primary > 0 {
		return primary
	}
	return fallback
}

// syncBookToDB runs one reconciliation and records the outcome on the tracker
// and in em_positions.json (SyncedAt / SyncErr) for display and debugging.
func (t *emTracker) syncBookToDB(book EMPositionBook) (syncResult, error) {
	res, err := t.syncToDB(book)
	if err == nil {
		if ferr := writeRealHoldingsFile(book); ferr != nil {
			log.Printf("real_account_holdings sync failed: %v", ferr)
		}
	}
	now := time.Now()
	t.mu.Lock()
	t.syncAttempt = now
	if err == nil {
		t.syncAt = now
		t.syncErr = ""
		t.lastSync = res
	} else {
		t.syncErr = oneLine(err.Error())
	}
	if t.hasBook {
		t.book.SyncedAt = t.syncAt
		t.book.SyncErr = t.syncErr
		t.live.SyncedAt = t.syncAt
		t.live.SyncErr = t.syncErr
	}
	snapshot := t.book
	has := t.hasBook
	t.mu.Unlock()
	if has {
		saveEMBook(snapshot)
	}
	return res, err
}

// ensureDBSynced makes sure the loaded book gets pushed into the console DB
// shortly after start-up, and retries failed syncs every couple of minutes
// without waiting for the next OCR refresh.
func (t *emTracker) ensureDBSynced(now time.Time) {
	if t == nil || !t.configured() {
		// Remote clients only read the host's snapshot; the host owns DB sync.
		return
	}
	if t == nil || t.client == nil {
		return
	}
	t.mu.Lock()
	need := t.hasBook && (t.syncAt.IsZero() || (t.syncErr != "" && now.Sub(t.syncAttempt) > 2*time.Minute))
	retryOK := t.syncAttempt.IsZero() || now.Sub(t.syncAttempt) > 2*time.Minute
	book := t.book
	t.mu.Unlock()
	if !need || !retryOK {
		return
	}
	if _, err := t.syncBookToDB(book); err != nil {
		log.Printf("em holdings sync to db failed: %v", err)
	}
}

// realHoldingsPath is the host-side snapshot consumed by
// `smart_condition_orders.py --account real`. It lives inside the repo, so it
// is only updated on machines that actually have that directory (the Linux
// host); remote/Windows clients skip it silently. Tests override the path.
var realHoldingsPath = "/data/work/SelectStock/data/paper_book/real_account_holdings.json"

type realHoldingEntry struct {
	Code            string  `json:"code"`
	Name            string  `json:"name"`
	Qty             int     `json:"qty"`
	CostBasis       float64 `json:"cost_basis"`
	LastPrice       float64 `json:"last_price"`
	PnLPct          float64 `json:"pnl_pct"`
	ExitTargetRatio float64 `json:"exit_target_ratio"`
	ExitTargetPrice float64 `json:"exit_target_price"`
	Note            string  `json:"note"`
}

type realHoldingsDoc struct {
	Note          string             `json:"_note"`
	Account       string             `json:"account"`
	CashAvailable float64            `json:"cash_available"`
	CapturedAt    string             `json:"captured_at"`
	Holdings      []realHoldingEntry `json:"holdings"`
}

// writeRealHoldingsFile mirrors the OCR book into real_account_holdings.json,
// keeping the existing account label/_note conventions of that file. It is
// best-effort: a missing directory (remote client) returns nil.
func writeRealHoldingsFile(book EMPositionBook) error {
	if len(book.Positions) == 0 && book.TotalAssets <= 0 {
		return errors.New("持仓快照为空，跳过 real_account_holdings.json")
	}
	dir := filepath.Dir(realHoldingsPath)
	if st, err := os.Stat(dir); err != nil || !st.IsDir() {
		return nil
	}
	account := "东方财富真实资金账户"
	if raw, err := os.ReadFile(realHoldingsPath); err == nil {
		var old realHoldingsDoc
		if json.Unmarshal(raw, &old) == nil && strings.TrimSpace(old.Account) != "" {
			account = old.Account
		}
	}
	doc := realHoldingsDoc{
		Account:       account,
		CashAvailable: round2(book.Cash),
	}
	doc.CapturedAt = book.UpdatedAt.Format("2006-01-02T15:04:05")
	if book.UpdatedAt.IsZero() {
		doc.CapturedAt = time.Now().Format("2006-01-02T15:04:05")
	}
	doc.Note = fmt.Sprintf("东方财富真实资金账户持仓快照（由 SelectStock 小助理从客户端持仓页 OCR 自动同步，%s）。用于 smart_condition_orders.py --account real 生成回本/减亏条件单。真实账户与 SelectStock 模拟盘（¥25000）是两套独立账户，持仓完全不同。", doc.CapturedAt)
	doc.Holdings = make([]realHoldingEntry, 0, len(book.Positions))
	for _, p := range book.Positions {
		if p.Code == "" || p.Qty <= 0 {
			continue
		}
		isETF := strings.HasPrefix(p.Code, "5") || strings.HasPrefix(p.Code, "1")
		feeRate := 0.001
		unit := "股"
		if isETF {
			feeRate = 0.0005
			unit = "份"
		}
		breakeven := p.Cost / (1 - feeRate)
		// ETF 报价精度 0.001/保本 4 位；股票保本 2 位。
		beStr := fmt.Sprintf("%.2f", breakeven)
		if isETF {
			breakeven = math.Round(breakeven*10000+1e-9) / 10000
			beStr = strconv.FormatFloat(breakeven, 'f', -1, 64)
		} else {
			breakeven = math.Round(breakeven*100+1e-9) / 100
		}
		costStr := strconv.FormatFloat(entryCost(p.Cost), 'f', -1, 64)
		pnlPct := p.PnLPct
		if pnlPct == 0 && p.Cost > 0 && p.Price > 0 {
			pnlPct = (p.Price/p.Cost - 1) * 100
		}
		entry := realHoldingEntry{
			Code:            p.Code,
			Name:            syncNameFn(p.Code, p.Name),
			Qty:             p.Qty,
			CostBasis:       round4(p.Cost),
			LastPrice:       round4(p.Price),
			PnLPct:          math.Round(pnlPct*1000) / 1000,
			ExitTargetRatio: 1.0,
			ExitTargetPrice: round4(p.Cost),
		}
		if entry.Name == "" {
			entry.Name = p.Name
		}
		entry.Note = fmt.Sprintf("回本价卖出：涨回成本 %s（含费保本约 %s）附近减亏了结 %d %s；不割肉。",
			costStr, beStr, p.Qty, unit)
		doc.Holdings = append(doc.Holdings, entry)
	}
	out, err := json.MarshalIndent(doc, "", "  ")
	if err != nil {
		return err
	}
	out = append(out, '\n')
	tmp := realHoldingsPath + ".tmp"
	if err := os.WriteFile(tmp, out, 0644); err != nil {
		return err
	}
	return os.Rename(tmp, realHoldingsPath)
}

// SyncStatusLine describes the last DB sync for chat replies.
func (t *emTracker) SyncStatusLine() string {
	if t == nil {
		return ""
	}
	b := t.Current()
	if b.SyncedAt.IsZero() && b.SyncErr == "" {
		return "尚未同步到 SelectStock 数据库持仓。"
	}
	if b.SyncErr != "" {
		return "同步到 SelectStock 数据库持仓失败：" + b.SyncErr
	}
	return fmt.Sprintf("已同步到 SelectStock 数据库持仓（%s，数据库现有 %d 只）。", b.SyncedAt.Format("15:04:05"), len(b.Positions))
}
