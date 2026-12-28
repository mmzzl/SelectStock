package main

import (
	"strings"
	"testing"
)

func sampleSnapshot() Snapshot {
	s := Snapshot{APIOnline: true}
	s.State.Cash = 473.75
	s.State.StartEquity = 25000
	s.State.Holding = Holding{
		Code: "002414", Qty: 2600, CostBasis: 10.2551, BuyDate: "2026-12-28",
	}
	s.Quote = Quote{Code: "002414", Price: 10.67, ChangePct: 1.62}
	s.HasQuote = true
	s.Order = PaperOrder{Code: "000620", LimitPrice: 1.73, Qty: 200, Amount: 346, SignalDay: "2026-12-28"}
	s.Target = PaperTarget{Code: "000620", PriceBaseClose: 1.77, LimitPrice: 1.73, QtyHint: 200}
	s.Messages = []MessageItem{{Title: "持仓诊断完成", Content: "共诊断 1 只持仓"}}
	s.News.Day = "2026-12-27"
	s.News.Counts.Bullish = 75
	return s
}

func TestReplies(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	a := newAssistant(Config{})
	s := sampleSnapshot()
	cases := []struct {
		q    string
		want []string
	}{
		{"你好", []string{"SelectStock"}},
		{"现在持仓怎么样", []string{"002414", "2600"}},
		{"我赚了多少", []string{"1078"}},
		{"明天买什么", []string{"000620", "1.73"}},
		{"盯价目标是什么", []string{"000620"}},
		{"最近成交", []string{"流水"}},
		{"有什么消息", []string{"持仓诊断完成"}},
		{"今天的消息面", []string{"利好", "75"}},
		{"止损规则是什么", []string{"-5%", "25000"}},
		{"002414 现价", []string{"10.67"}},
		{"8010 状态", []string{"在线"}},
	}
	for _, tc := range cases {
		got := a.Reply(tc.q, &s)
		for _, w := range tc.want {
			if !strings.Contains(got, w) {
				t.Errorf("Q=%q want %q in %q", tc.q, w, got)
			}
		}
	}
}

func TestJWTAndQuote(t *testing.T) {
	secret := readJWTSecret()
	if len(secret) < 32 {
		t.Fatalf("unexpected jwt secret length %d", len(secret))
	}
	tok := signAccessToken(adminUserIDDef, secret, 3600)
	if strings.Count(tok, ".") != 2 {
		t.Fatalf("bad jwt: %q", tok)
	}
	q, err := fetchQuote("002414")
	if err != nil || q.Price <= 0 {
		t.Fatalf("quote failed: %v %+v", err, q)
	}
}
