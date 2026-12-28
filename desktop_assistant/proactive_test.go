package main

import (
	"strings"
	"testing"
	"time"
)

func levels(events []ProactiveEvent) map[string]string {
	m := map[string]string{}
	for _, e := range events {
		m[e.Key] = e.Level
	}
	return m
}

func hasPrefix(events []ProactiveEvent, prefix string) bool {
	for _, e := range events {
		if strings.HasPrefix(e.Key, prefix) {
			return true
		}
	}
	return false
}

func TestProactiveBaselineAndEvents(t *testing.T) {
	p := newProactiveState()
	rules := builtinRuleDigest()
	base := sampleSnapshot()

	// First poll establishes a baseline with no alerts (including a prior fill).
	base.Ledger = []LedgerRow{{Date: "2026-12-27", Code: "002414", Action: "buy", Price: 10.25, Qty: 2600}}
	if evs := p.detect(&base, rules); len(evs) != 0 {
		t.Fatalf("baseline should emit nothing, got %+v", evs)
	}

	// New message + new order + new ledger fill.
	next := base
	next.Messages = append([]MessageItem{{Title: "止损触发", Content: "已触价", CreatedAt: "2026-12-28T14:30:00", EventCode: "exit_filled"}}, base.Messages...)
	next.Order = PaperOrder{Code: "600111", LimitPrice: 9.88, Qty: 100, Amount: 988, SignalDay: "2026-12-29"}
	next.Ledger = []LedgerRow{{Date: "2026-12-28", Code: "002414", Action: "sell", Price: 10.80, Qty: 2600}}
	evs := p.detect(&next, rules)
	lv := levels(evs)
	if lv["msg:止损触发|2026-12-28T14:30:00|exit_filled"] != "info" {
		t.Fatalf("expected new-message alert, got %+v", evs)
	}
	if !hasPrefix(evs, "order:600111") {
		t.Fatalf("expected new-order alert, got %+v", evs)
	}
	if !hasPrefix(evs, "ledger:2026-12-28|002414|sell") {
		t.Fatalf("expected new-ledger alert, got %+v", evs)
	}

	// Same snapshot produces no duplicate alerts.
	if dup := p.detect(&next, rules); len(dup) != 0 {
		t.Fatalf("expected dedup, got %+v", dup)
	}
}

func TestProactiveStopLossAndBreakeven(t *testing.T) {
	p := newProactiveState()
	rules := builtinRuleDigest()

	// Baseline slightly in profit.
	base := sampleSnapshot()
	base.Quote.Price = 10.30 // cost 10.2551 -> small profit
	if evs := p.detect(&base, rules); len(evs) != 0 {
		t.Fatalf("baseline should be quiet, got %+v", evs)
	}

	// Falls into loss, near stop-loss (stopPrice = 10.2551*0.95 = 9.7423; *1.02 = 9.937).
	near := base
	near.Quote.Price = 9.90
	evs := p.detect(&near, rules)
	if !hasPrefix(evs, "stop:near:002414") {
		t.Fatalf("expected near-stop alert, got %+v", evs)
	}

	// Breaches stop-loss.
	hit := near
	hit.Quote.Price = 9.60
	evs = p.detect(&hit, rules)
	if levels(evs)["stop:hit:002414:"+time.Now().Format("2006-01-02")] != "urgent" {
		t.Fatalf("expected urgent stop-hit alert, got %+v", evs)
	}

	// Recovers into profit -> breakeven crossed.
	profit := hit
	profit.Quote.Price = 10.50
	evs = p.detect(&profit, rules)
	if !hasPrefix(evs, "breakeven:002414") {
		t.Fatalf("expected breakeven alert, got %+v", evs)
	}
}

func TestProactiveOfflineAndRecovery(t *testing.T) {
	p := newProactiveState()
	rules := builtinRuleDigest()
	base := sampleSnapshot()
	p.detect(&base, rules)

	off := base
	off.APIOnline = false
	if !hasPrefix(p.detect(&off, rules), "api:offline") {
		t.Fatal("expected offline alert")
	}
	back := base
	if !hasPrefix(p.detect(&back, rules), "api:online") {
		t.Fatal("expected recovery alert")
	}
}

func TestConfigDefaultsAndBuiltinRules(t *testing.T) {
	r := builtinRuleDigest()
	if r.Version != "2026-11-12" || r.Account.Capital != 25000 || r.Exit.StopPct != -0.05 || r.Exit.MaxHoldTradingDays != 10 {
		t.Fatalf("builtin rules drifted from authoritative source: %+v", r)
	}
	cfg := Config{APIBase: "https://www.luro.uno", Token: "header.payload.sig", AdminID: adminUserIDDef}
	c := newAPIClient(cfg)
	if got := c.accessToken(); got != cfg.Token {
		t.Fatalf("remote token should be used verbatim, got %q", got)
	}
	if !cfg.notificationsOn() {
		t.Fatal("notifications should default to on")
	}
}
