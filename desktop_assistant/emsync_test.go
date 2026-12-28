package main

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

// fakeHoldingsAPI is a tiny in-memory stand-in for /api/v1/holdings.
type fakeHoldingsAPI struct {
	mu     sync.Mutex
	rows   map[string]dbHolding // by id
	nextID int
	calls  []string
}

func newFakeHoldingsAPI(rows ...dbHolding) *fakeHoldingsAPI {
	f := &fakeHoldingsAPI{rows: map[string]dbHolding{}, nextID: 1}
	for _, r := range rows {
		if r.ID == "" {
			r.ID = "h" + string(rune('0'+len(f.rows)))
		}
		f.rows[r.ID] = r
	}
	return f
}

func (f *fakeHoldingsAPI) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.calls = append(f.calls, r.Method+" "+r.URL.Path)
	body, _ := io.ReadAll(r.Body)
	reply := func(data any) {
		raw, _ := json.Marshal(map[string]any{"success": true, "code": 0, "message": "ok", "data": data})
		_, _ = w.Write(raw)
	}
	path := strings.TrimPrefix(r.URL.Path, "/api/v1/holdings")
	switch {
	case r.Method == http.MethodGet && path == "":
		out := []dbHolding{}
		for _, row := range f.rows {
			out = append(out, row)
		}
		reply(out)
	case r.Method == http.MethodPost && path == "":
		var in holdingCreate
		_ = json.Unmarshal(body, &in)
		for _, row := range f.rows {
			if row.Code == in.Code {
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"success":false,"code":400,"message":"duplicate"}`))
				return
			}
		}
		id := "new" + string(rune('0'+f.nextID))
		f.nextID++
		f.rows[id] = dbHolding{ID: id, Code: in.Code, Name: in.Name, Quantity: in.Quantity,
			CostPrice: in.CostPrice, Enabled: in.Enabled, DerivedFromTrades: in.DerivedFromTrades}
		reply(f.rows[id])
	case r.Method == http.MethodPut && strings.HasPrefix(path, "/"):
		id := strings.TrimPrefix(path, "/")
		row, ok := f.rows[id]
		if !ok {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"success":false,"code":404,"message":"not found"}`))
			return
		}
		var up holdingUpdate
		_ = json.Unmarshal(body, &up)
		if up.Name != nil {
			row.Name = *up.Name
		}
		if up.Quantity != nil {
			row.Quantity = *up.Quantity
		}
		if up.CostPrice != nil {
			row.CostPrice = *up.CostPrice
		}
		if up.Enabled != nil {
			row.Enabled = *up.Enabled
		}
		if up.DerivedFromTrades != nil {
			row.DerivedFromTrades = *up.DerivedFromTrades
		}
		f.rows[id] = row
		reply(row)
	case r.Method == http.MethodDelete && strings.HasPrefix(path, "/"):
		id := strings.TrimPrefix(path, "/")
		delete(f.rows, id)
		reply(map[string]any{})
	default:
		w.WriteHeader(http.StatusNotFound)
	}
}

func newTestSyncTracker(srv *httptest.Server) *emTracker {
	return &emTracker{
		client: &apiClient{cfg: Config{APIBase: srv.URL, Token: "test-token"}, http: srv.Client()},
	}
}

func TestSyncToDBReconcilesConsoleHoldings(t *testing.T) {
	api := newFakeHoldingsAPI(
		dbHolding{ID: "old1", Code: "601188", Name: "龙江交通", Quantity: 1400, CostPrice: 4.31, Enabled: true, DerivedFromTrades: true},
		dbHolding{ID: "old2", Code: "588780", Name: "芯片设计ETF", Quantity: 10600, CostPrice: 1.0745, Enabled: true, DerivedFromTrades: true},
	)
	srv := httptest.NewServer(api)
	defer srv.Close()

	orig := syncNameFn
	syncNameFn = func(code, fallback string) string {
		return map[string]string{"588780": "科创芯片设计ETF", "002187": "广百股份"}[code]
	}
	defer func() { syncNameFn = orig }()

	tr := newTestSyncTracker(srv)
	book := EMPositionBook{
		TotalAssets: 20639.85,
		Positions: []EMPosition{
			{Code: "588780", Name: "科创芯片设", Qty: 21700, Cost: 0.756},
			{Code: "002187", Name: "广百股份", Qty: 1400, Cost: 7.294},
		},
	}
	res, err := tr.syncToDB(book)
	if err != nil {
		t.Fatalf("syncToDB: %v", err)
	}
	if res.Added != 1 || res.Updated != 1 || res.Removed != 1 || res.Total != 2 {
		t.Fatalf("unexpected result: %+v", res)
	}
	if len(api.rows) != 2 {
		t.Fatalf("expected 2 rows, got %d: %+v", len(api.rows), api.rows)
	}
	var got588780, got002187 *dbHolding
	for _, row := range api.rows {
		r := row
		switch row.Code {
		case "588780":
			got588780 = &r
		case "002187":
			got002187 = &r
		case "601188":
			t.Fatalf("stale 601188 should have been removed")
		}
	}
	if got588780 == nil || got588780.Quantity != 21700 || got588780.CostPrice != 0.756 || got588780.Name != "科创芯片设计ETF" || got588780.DerivedFromTrades {
		t.Fatalf("588780 not reconciled: %+v", got588780)
	}
	if got002187 == nil || got002187.Quantity != 1400 || got002187.CostPrice != 7.294 || !got002187.Enabled || got002187.DerivedFromTrades {
		t.Fatalf("002187 not created correctly: %+v", got002187)
	}

	// Second pass with the same book must be a no-op (no writes).
	before := len(api.calls)
	res2, err := tr.syncToDB(book)
	if err != nil {
		t.Fatalf("second syncToDB: %v", err)
	}
	if res2.changed() {
		t.Fatalf("second pass should not change anything: %+v", res2)
	}
	for _, c := range api.calls[before:] {
		if !strings.HasPrefix(c, "GET ") {
			t.Fatalf("second pass issued a write: %v", c)
		}
	}
}

func TestSyncToDBRefusesEmptyBook(t *testing.T) {
	api := newFakeHoldingsAPI(dbHolding{ID: "old1", Code: "601188", Name: "龙江交通", Quantity: 1400, CostPrice: 4.31, Enabled: true})
	srv := httptest.NewServer(api)
	defer srv.Close()
	tr := newTestSyncTracker(srv)
	if _, err := tr.syncToDB(EMPositionBook{}); err == nil {
		t.Fatal("empty book with zero total assets should be refused")
	}
	if len(api.calls) != 0 || len(api.rows) != 1 {
		t.Fatalf("refused sync must not touch the API: calls=%v rows=%d", api.calls, len(api.rows))
	}
}

func TestSyncToDBClearsAccountWhenOnlyCashLeft(t *testing.T) {
	api := newFakeHoldingsAPI(dbHolding{ID: "old1", Code: "601188", Name: "龙江交通", Quantity: 1400, CostPrice: 4.31, Enabled: true})
	srv := httptest.NewServer(api)
	defer srv.Close()
	tr := newTestSyncTracker(srv)
	res, err := tr.syncToDB(EMPositionBook{TotalAssets: 5000, Cash: 5000})
	if err != nil {
		t.Fatalf("syncToDB: %v", err)
	}
	if res.Removed != 1 || len(api.rows) != 0 {
		t.Fatalf("expected account cleared: res=%+v rows=%d", res, len(api.rows))
	}
}

func TestWriteRealHoldingsFileMirrorsBook(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "real_account_holdings.json")
	if err := os.WriteFile(p, []byte(`{"account":"东方财富真实资金账户 · 龚雪松","holdings":[]}`), 0644); err != nil {
		t.Fatal(err)
	}
	origPath, origName := realHoldingsPath, syncNameFn
	realHoldingsPath = p
	syncNameFn = func(code, fallback string) string {
		if code == "588780" {
			return "科创芯片设计ETF国联安"
		}
		return fallback
	}
	defer func() { realHoldingsPath, syncNameFn = origPath, origName }()

	book := EMPositionBook{
		UpdatedAt:   time.Date(2026, 12, 28, 22, 27, 37, 0, time.Local),
		Cash:        70.35,
		TotalAssets: 20639.85,
		Positions: []EMPosition{
			{Code: "588780", Name: "科创芯片设", Qty: 21700, Cost: 0.756, Price: 0.655, PnLPct: -13.36},
			{Code: "002187", Name: "广百股份", Qty: 1400, Cost: 7.294, Price: 4.54, PnLPct: -37.757},
		},
	}
	if err := writeRealHoldingsFile(book); err != nil {
		t.Fatalf("writeRealHoldingsFile: %v", err)
	}
	raw, err := os.ReadFile(p)
	if err != nil {
		t.Fatal(err)
	}
	var doc realHoldingsDoc
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("bad json: %v\n%s", err, raw)
	}
	if doc.Account != "东方财富真实资金账户 · 龚雪松" {
		t.Fatalf("account label not preserved: %q", doc.Account)
	}
	if doc.CashAvailable != 70.35 || doc.CapturedAt != "2026-12-28T22:27:37" || len(doc.Holdings) != 2 {
		t.Fatalf("unexpected doc header: %+v", doc)
	}
	h := doc.Holdings[0]
	if h.Code != "588780" || h.Name != "科创芯片设计ETF国联安" || h.Qty != 21700 || h.CostBasis != 0.756 || h.ExitTargetPrice != 0.756 || h.ExitTargetRatio != 1.0 {
		t.Fatalf("unexpected 588780 entry: %+v", h)
	}
	if !strings.Contains(h.Note, "21700 份") || !strings.Contains(h.Note, "0.756") {
		t.Fatalf("unexpected note: %s", h.Note)
	}
	h2 := doc.Holdings[1]
	if h2.Code != "002187" || h2.Name != "广百股份" || h2.Qty != 1400 || h2.CostBasis != 7.294 || !strings.Contains(h2.Note, "1400 股") {
		t.Fatalf("unexpected 002187 entry: %+v", h2)
	}
	if !strings.Contains(doc.Note, "OCR 自动同步") {
		t.Fatalf("note not updated: %s", doc.Note)
	}
	// Directory missing (remote client) must be a silent no-op.
	realHoldingsPath = filepath.Join(dir, "missing", "real_account_holdings.json")
	if err := writeRealHoldingsFile(book); err != nil {
		t.Fatalf("missing dir should be a no-op, got %v", err)
	}
}
