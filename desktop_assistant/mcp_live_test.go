//go:build mcp_live

package main

import (
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// Live end-to-end check against the real browser-mcp binary and a real
// headless Chrome. Manual only:
//
//	go test -tags mcp_live -run TestLiveBrowserMCP -v
func TestLiveBrowserMCP(t *testing.T) {
	bin := defaultBrowserMCPPath()
	if bin == "" {
		t.Skip("browser-mcp binary not found on this machine")
	}
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	m := newMCPManager(map[string]MCPServerConfig{
		"browser": {Command: bin, DenyTools: []string{"browser_upload"}, TimeoutSec: 60},
	})
	defer m.Close()
	m.refresh()
	t.Logf("exposed tools: %v", m.ToolNames())
	if !m.allowed("mcp_browser_navigate") || m.allowed("mcp_browser_upload") {
		t.Fatalf("unexpected whitelist: %v", m.ToolNames())
	}

	nav, err := m.Call("mcp_browser_navigate", map[string]any{"url": "https://example.com"})
	if err != nil {
		t.Fatalf("navigate failed: %v", err)
	}
	t.Logf("navigate result: %s", nav)
	if !strings.Contains(nav, "Example") {
		t.Fatalf("unexpected navigate result: %s", nav)
	}

	shot := filepath.Join(t.TempDir(), "shot.png")
	res, err := m.Call("mcp_browser_screenshot", map[string]any{"save_path": shot, "full_page": true})
	if err != nil {
		t.Fatalf("screenshot failed: %v", err)
	}
	t.Logf("screenshot result: %s", res)
	st, err := os.Stat(shot)
	if err != nil || st.Size() < 2000 {
		t.Fatalf("screenshot not saved properly: %v %v", st, err)
	}
	t.Logf("screenshot size: %d bytes", st.Size())
}

// Live check with the local LLM choosing a real browser tool on its own
// (no explicit URL-command fast path): manual only.
func TestLiveBrainPicksBrowserTool(t *testing.T) {
	cfg := Config{LLMURL: "http://127.0.0.1:8190/v1/chat/completions", LLMModel: "qwen2.5-7b"}
	resp, err := (&http.Client{Timeout: 5 * time.Second}).Get("http://127.0.0.1:8190/v1/models")
	if err != nil {
		t.Skip("local llama-server not reachable")
	}
	resp.Body.Close()
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	cfg.MCPServers = defaultMCPServers()
	a := newAssistant(cfg)
	defer a.Close()
	a.mcp.refresh()
	s := sampleSnapshot()
	start := time.Now()
	ans, _ := a.ReplyWithAction("用浏览器工具打开百度这个网站，告诉我页面标题是什么", &s)
	t.Logf("elapsed=%s\nanswer: %s", time.Since(start).Round(time.Millisecond), ans)
	if !strings.Contains(ans, "百度") && !strings.Contains(strings.ToLower(ans), "example") && !strings.Contains(ans, "工具") {
		t.Fatalf("model did not manage to use browser tool: %s", ans)
	}
}

// Live check against the real eastmoney-mcp server and the Windows VM.
// Manual only: go test -tags mcp_live -run TestLiveEastmoneyMCP -v
func TestLiveEastmoneyMCP(t *testing.T) {
	bin := "/data/work/eastmoney-mcp/eastmoney-mcp"
	if _, err := os.Stat(bin); err != nil {
		t.Skip("eastmoney-mcp binary not found")
	}
	// NOTE: do not override XDG_CONFIG_HOME here — eastmoney-mcp reads its
	// own ~/.config/eastmoney-mcp/config.json (ssh target, points, ocr).
	m := newMCPManager(map[string]MCPServerConfig{
		"em": {
			Command:        bin,
			DenyTools:      []string{"em_place_order", "em_cancel_order"},
			TimeoutSec:     120,
			MaxResultRunes: 5000,
		},
	})
	defer m.Close()
	m.refresh()
	t.Logf("exposed tools: %v", m.ToolNames())
	if !m.allowed("mcp_em_status") || !m.allowed("mcp_em_positions") || !m.allowed("mcp_em_analyze") {
		t.Fatalf("expected read-only em tools to be exposed: %v", m.ToolNames())
	}
	if m.allowed("mcp_em_place_order") || m.allowed("mcp_em_cancel_order") {
		t.Fatalf("trading tools must be denied: %v", m.ToolNames())
	}
	if _, err := m.Call("mcp_em_place_order", map[string]any{"side": "buy", "code": "002187", "price": 4.5, "qty": 100}); err == nil {
		t.Fatal("mcp_em_place_order must not be callable")
	}
	st, err := m.Call("mcp_em_status", nil)
	if err != nil {
		t.Fatalf("em_status failed: %v", err)
	}
	t.Logf("em_status: %s", st)
	if !strings.Contains(st, "桌面代理") {
		t.Fatalf("unexpected em_status output: %s", st)
	}
}

// Live end-to-end check: the local LLM should pick mcp_em_positions on its own
// and answer from the Python-OCR result. Manual only:
//
//	go test -tags mcp_live -run TestLiveBrainPicksEastmoneyTool -v
func TestLiveBrainPicksEastmoneyTool(t *testing.T) {
	xdg := os.Getenv("XDG_CONFIG_HOME")
	if xdg == "" {
		home, _ := os.UserHomeDir()
		xdg = filepath.Join(home, ".config")
	}
	resp, err := (&http.Client{Timeout: 5 * time.Second}).Get("http://127.0.0.1:8190/v1/models")
	if err != nil {
		t.Skip("local llama-server not reachable")
	}
	resp.Body.Close()
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	t.Setenv("SELECTSTOCK_VOICE", "0")
	cfg := Config{LLMURL: "http://127.0.0.1:8190/v1/chat/completions", LLMModel: "qwen2.5-7b"}
	cfg.MCPServers = map[string]MCPServerConfig{
		"em": {
			Command:        "/data/work/eastmoney-mcp/eastmoney-mcp",
			DenyTools:      []string{"em_place_order", "em_cancel_order"},
			TimeoutSec:     120,
			MaxResultRunes: 5000,
			// Child must keep reading the real eastmoney config, not the test temp dir.
			Env: []string{"XDG_CONFIG_HOME=" + xdg},
		},
	}
	a := newAssistant(cfg)
	defer a.Close()
	a.mcp.refresh()
	if !a.mcp.allowed("mcp_em_positions") {
		t.Fatalf("eastmoney tools not loaded: %v", a.mcp.ToolNames())
	}
	s := sampleSnapshot()
	start := time.Now()
	ans, _ := a.ReplyWithAction("看看东方财富客户端里现在持仓有哪些股票", &s)
	t.Logf("elapsed=%s\nanswer: %s", time.Since(start).Round(time.Millisecond), ans)
	if !strings.Contains(ans, "588780") && !strings.Contains(ans, "002187") && !strings.Contains(ans, "广百") && !strings.Contains(ans, "科创") {
		t.Fatalf("answer did not cite eastmoney positions: %s", ans)
	}
}

// Live check of the EastMoney position tracker: real MCP + real VM OCR.
// Manual only: go test -tags mcp_live -run TestLiveEMTrackerRefresh -v
func TestLiveEMTrackerRefresh(t *testing.T) {
	bin := "/data/work/eastmoney-mcp/eastmoney-mcp"
	if _, err := os.Stat(bin); err != nil {
		t.Skip("eastmoney-mcp binary not found")
	}
	if os.Getenv("XDG_CONFIG_HOME") != "" {
		t.Skip("run without XDG_CONFIG_HOME override so the tracker uses the real config dir")
	}
	m := newMCPManager(map[string]MCPServerConfig{
		"em": {
			Command:        bin,
			DenyTools:      []string{"em_place_order", "em_cancel_order"},
			TimeoutSec:     120,
			MaxResultRunes: 2200,
		},
	})
	defer m.Close()
	m.refresh()
	if !m.allowed("mcp_em_positions") {
		t.Fatalf("em tools not loaded: %v", m.ToolNames())
	}
	tr := newEMTracker(Config{}, m)
	book, events, err := tr.Refresh()
	if err != nil {
		t.Fatalf("refresh: %v", err)
	}
	t.Logf("events=%d\n%s", len(events), book.Summary())
	if book.UpdatedAt.IsZero() || len(book.Positions) == 0 {
		t.Fatalf("empty book: %+v", book)
	}
	found := false
	for _, p := range book.Positions {
		if p.Code == "002187" || p.Code == "588780" {
			found = true
		}
		if p.Qty <= 0 || p.Price <= 0 || p.Cost <= 0 {
			t.Fatalf("bad position row: %+v", p)
		}
	}
	if !found {
		t.Fatalf("expected known positions, got %+v", book.Positions)
	}
}

// Live end-to-end check: "更新一下持仓" in chat goes straight to the
// EastMoney tracker and answers with real OCR numbers. Manual only.
func TestLiveEMCommandUpdate(t *testing.T) {
	bin := "/data/work/eastmoney-mcp/eastmoney-mcp"
	if _, err := os.Stat(bin); err != nil {
		t.Skip("eastmoney-mcp binary not found")
	}
	realXDG := os.Getenv("XDG_CONFIG_HOME")
	if realXDG == "" {
		home, _ := os.UserHomeDir()
		realXDG = filepath.Join(home, ".config")
	}
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	cfg := Config{MCPServers: map[string]MCPServerConfig{
		// Child must keep reading the real eastmoney-mcp config (ssh/ocr).
		"em": {Command: bin, Env: []string{"XDG_CONFIG_HOME=" + realXDG},
			DenyTools: []string{"em_place_order", "em_cancel_order"}, TimeoutSec: 120, MaxResultRunes: 2200},
	}}
	a := newAssistant(cfg)
	defer a.Close()
	a.mcp.refresh()
	s := sampleSnapshot()
	ans, _ := a.ReplyWithAction("小助理更新一下持仓", &s)
	t.Logf("answer:\n%s", ans)
	for _, want := range []string{"东方财富实盘持仓", "002187", "588780", "监控"} {
		if !strings.Contains(ans, want) {
			t.Fatalf("answer missing %q: %s", want, ans)
		}
	}
	// Cached follow-up must be instant and mention the monitor status.
	if again, ok := a.tryEMCommand("东方财富持仓"); !ok || !strings.Contains(again, "002187") || !strings.Contains(again, "监控") {
		t.Fatalf("cached query failed: ok=%v %s", ok, again)
	}
}
