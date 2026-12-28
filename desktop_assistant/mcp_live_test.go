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
