package main

import (
	"errors"
	"fmt"
	"log"
	"math"
	"net/http"
	"sort"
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
