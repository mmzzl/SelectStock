package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func makeTrendBars(n int) []klineBar {
	bars := make([]klineBar, n)
	for i := 0; i < n; i++ {
		c := 9.0 + float64(i)*0.03
		bars[i] = klineBar{
			Date:   "2026-10-01",
			Open:   c - 0.05,
			High:   c + 0.1,
			Low:    c - 0.1,
			Close:  c,
			Volume: 1000 + float64(i)*10,
		}
	}
	return bars
}

func TestComputeTech(t *testing.T) {
	tech, ok := computeTech(makeTrendBars(60))
	if !ok {
		t.Fatal("expected tech stats")
	}
	if tech.Trend != "多头排列" {
		t.Fatalf("trend = %s", tech.Trend)
	}
	if tech.MA5 <= tech.MA10 || tech.MA10 <= tech.MA20 {
		t.Fatalf("moving averages not ordered: %+v", tech)
	}
	if tech.High20 <= tech.Low20 || tech.Pos20 < 0 || tech.Pos20 > 100 {
		t.Fatalf("range invalid: %+v", tech)
	}
	if tech.Chg20 <= 0 {
		t.Fatalf("expected positive 20d change, got %.2f", tech.Chg20)
	}
	if _, ok := computeTech(makeTrendBars(3)); ok {
		t.Fatal("too few bars should fail")
	}
}

func TestAdviceQueryIntent(t *testing.T) {
	for _, q := range []string{"帮我分析一下持仓", "对 002414 怎么看", "给点建议", "技术面怎么样", "要不要卖"} {
		if !isAdviceQuery(q) {
			t.Fatalf("expected advice intent: %q", q)
		}
	}
	for _, q := range []string{"现在持仓怎么样", "规则是什么", "明天买什么", "最近成交"} {
		if isAdviceQuery(q) {
			t.Fatalf("unexpected advice intent: %q", q)
		}
	}
}

func TestBuildAdviceWithKline(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.URL.Path, "/api/v1/sector/kline") {
			http.NotFound(w, r)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"success": true, "code": 0, "message": "ok",
			"data": map[string]any{
				"code": "002414", "name": "高德红外",
				"bars": makeTrendBars(60),
			},
		})
	}))
	defer srv.Close()

	a := newAssistant(Config{APIBase: srv.URL, Token: "t"})
	s := sampleSnapshot()
	out := a.BuildAdvice(&s, "")
	for _, want := range []string{"持仓专业分析", "002414", "高德红外", "多头排列", "MA5", "止损价", "保本价", "风险收益", "盈亏比", "不构成投资建议"} {
		if !strings.Contains(out, want) {
			t.Fatalf("advice missing %q:\n%s", want, out)
		}
	}
	// Never fabricates order instructions.
	if strings.Contains(out, "立即买入") || strings.Contains(out, "立即卖出") {
		t.Fatalf("unexpected order instruction:\n%s", out)
	}
}

func TestBuildAdviceDegradesWithoutKline(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, "boom", http.StatusInternalServerError)
	}))
	defer srv.Close()
	a := newAssistant(Config{APIBase: srv.URL, Token: "t"})
	s := sampleSnapshot()
	out := a.BuildAdvice(&s, "")
	if !strings.Contains(out, "止损价") || !strings.Contains(out, "日 K 数据暂时取不到") {
		t.Fatalf("expected degraded advice with rule part, got:\n%s", out)
	}
	if strings.Contains(out, "MA5") {
		t.Fatalf("must not fabricate moving averages:\n%s", out)
	}
}
