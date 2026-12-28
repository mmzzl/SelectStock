package main

import (
	"bufio"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// TestMCPHelperProcess is not a real test: when re-executed with
// GO_WANT_MCP_HELPER=1 it behaves as a tiny stdio MCP server so the client
// can be exercised without any external dependency.
func TestMCPHelperProcess(t *testing.T) {
	if os.Getenv("GO_WANT_MCP_HELPER") != "1" {
		return
	}
	sc := bufio.NewScanner(os.Stdin)
	sc.Buffer(make([]byte, 1<<20), 1<<20)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if line == "" {
			continue
		}
		var req struct {
			ID     json.RawMessage `json:"id"`
			Method string          `json:"method"`
			Params json.RawMessage `json:"params"`
		}
		if json.Unmarshal([]byte(line), &req) != nil || len(req.ID) == 0 {
			continue
		}
		var result any
		switch req.Method {
		case "initialize":
			result = map[string]any{
				"protocolVersion": "2025-06-18",
				"capabilities":    map[string]any{"tools": map[string]any{}},
				"serverInfo":      map[string]any{"name": "fake-mcp", "version": "0.1"},
			}
		case "tools/list":
			result = map[string]any{"tools": []map[string]any{
				{"name": "fake_echo", "description": "回显文本"},
				{"name": "fake_forbidden", "description": "应被拒绝"},
				{"name": "fake_image", "description": "返回图片"},
				{"name": "fake_fail", "description": "返回错误"},
				{"name": "browser_navigate", "description": "打开网页"},
				{"name": "browser_screenshot", "description": "截图"},
			}}
		case "tools/call":
			var p struct {
				Name      string         `json:"name"`
				Arguments map[string]any `json:"arguments"`
			}
			_ = json.Unmarshal(req.Params, &p)
			switch p.Name {
			case "fake_echo":
				result = map[string]any{"content": []map[string]any{{"type": "text", "text": "echo:" + fmt.Sprint(p.Arguments["msg"])}}}
			case "fake_image":
				result = map[string]any{"content": []map[string]any{
					{"type": "image", "data": base64.StdEncoding.EncodeToString([]byte("PNGDATA")), "mimeType": "image/png"},
				}}
			case "fake_fail":
				result = map[string]any{"isError": true, "content": []map[string]any{{"type": "text", "text": "坏了"}}}
			case "browser_navigate":
				result = map[string]any{
					"content":           []map[string]any{{"type": "text", "text": `{"title":"Example Domain","url":"https://example.com"}`}},
					"structuredContent": map[string]any{"title": "Example Domain", "url": "https://example.com"},
				}
			case "browser_screenshot":
				if sp, ok := p.Arguments["save_path"].(string); ok {
					_ = os.WriteFile(sp, []byte("PNGDATA"), 0644)
				}
				result = map[string]any{"content": []map[string]any{{"type": "text", "text": "截图已保存"}}}
			default:
				result = map[string]any{"isError": true, "content": []map[string]any{{"type": "text", "text": "unknown tool"}}}
			}
		}
		resp, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": req.ID, "result": result})
		fmt.Println(string(resp))
	}
	os.Exit(0)
}

func fakeMCPConfig() map[string]MCPServerConfig {
	return map[string]MCPServerConfig{
		"fake": {
			Command:    os.Args[0],
			Args:       []string{"-test.run=^TestMCPHelperProcess$"},
			Env:        []string{"GO_WANT_MCP_HELPER=1"},
			DenyTools:  []string{"fake_forbidden"},
			TimeoutSec: 20,
		},
	}
}

func TestMCPWhitelistAndCall(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	m := newMCPManager(fakeMCPConfig())
	defer m.Close()
	m.refresh()

	names := map[string]bool{}
	for _, n := range m.ToolNames() {
		names[n] = true
	}
	if !names["mcp_fake_echo"] || !names["mcp_fake_image"] {
		t.Fatalf("expected exposed tools, got %v", m.ToolNames())
	}
	if names["mcp_fake_forbidden"] {
		t.Fatalf("denied tool must not be exposed: %v", m.ToolNames())
	}
	if !m.allowed("mcp_fake_echo") || m.allowed("mcp_fake_forbidden") || m.allowed("buy_stock") {
		t.Fatalf("whitelist mismatch")
	}
	section := m.PromptSection()
	if !strings.Contains(section, "mcp_fake_echo") || strings.Contains(section, "mcp_fake_forbidden") {
		t.Fatalf("prompt section wrong: %s", section)
	}

	out, err := m.Call("mcp_fake_echo", map[string]any{"msg": "你好"})
	if err != nil || out != "echo:你好" {
		t.Fatalf("echo call: %q err=%v", out, err)
	}
	if _, err := m.Call("mcp_fake_forbidden", nil); err == nil {
		t.Fatal("denied tool call must fail")
	}
	if _, err := m.Call("mcp_nope", nil); err == nil {
		t.Fatal("unknown tool call must fail")
	}
	if out, err := m.Call("mcp_fake_fail", nil); err != nil || !strings.Contains(out, "工具返回错误") {
		t.Fatalf("error result should be surfaced: %q err=%v", out, err)
	}

	// Inline base64 images must be persisted to disk instead of entering context.
	img, err := m.Call("mcp_fake_image", nil)
	if err != nil || !strings.Contains(img, "图片已保存到") {
		t.Fatalf("image result: %q err=%v", img, err)
	}
	idx := strings.Index(img, "图片已保存到 ")
	path := strings.TrimSpace(img[idx+len("图片已保存到 "):])
	if b, err := os.ReadFile(path); err != nil || string(b) != "PNGDATA" {
		t.Fatalf("saved image invalid: %v", err)
	}
}

// End-to-end brain flow: model picks an MCP tool, receives its output, and
// answers grounded in that output.
func TestBrainCallsMCPTool(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	var calls int
	var secondReq string
	llm := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		var body struct {
			Messages []struct {
				Content string `json:"content"`
			} `json:"messages"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		reply := `{"tool":"mcp_fake_echo","args":{"msg":"浏览器测试"},"reply":"我调一下工具～"}`
		if calls > 1 {
			secondReq = body.Messages[len(body.Messages)-1].Content
			reply = `{"tool":"","reply":"工具返回了：echo:浏览器测试"}`
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"choices": []map[string]any{{"message": map[string]any{"content": reply}}},
		})
	}))
	defer llm.Close()

	cfg := Config{LLMURL: llm.URL, LLMModel: "fake-model", MCPServers: fakeMCPConfig()}
	a := newAssistant(cfg)
	defer a.Close()
	a.mcp.refresh() // normally done in background; wait for it deterministically here

	s := sampleSnapshot()
	ans, _ := a.ReplyWithAction("帮我用测试工具回显一下", &s)
	if !strings.Contains(ans, "echo:浏览器测试") {
		t.Fatalf("brain did not use mcp tool result: %q", ans)
	}
	if !strings.Contains(secondReq, "工具 mcp_fake_echo 的结果：echo:浏览器测试") {
		t.Fatalf("tool result not fed back to model: %q", secondReq)
	}
	if calls != 2 {
		t.Fatalf("expected two LLM turns, got %d", calls)
	}
}

// Explicit URL commands are handled deterministically (no LLM involved).
func TestBrowserCommandFastPath(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	t.Setenv("SELECTSTOCK_MCP", "")
	cfg := fakeMCPConfig()
	// Rename server to "browser" so exposed names are mcp_browser_navigate etc.
	cfg["browser"] = cfg["fake"]
	delete(cfg, "fake")
	m := newMCPManager(cfg)
	defer m.Close()
	m.refresh()

	a := &Assistant{mcp: m, consoleURL: "https://www.luro.uno", mem: &Memory{Persona: defaultPersona}}
	ans, ok := a.tryBrowserCommand("帮我打开 https://example.com 并截个图")
	if !ok {
		t.Fatal("browser command was not recognised")
	}
	if !strings.Contains(ans, "Example Domain") || !strings.Contains(ans, "整页截图已保存到") {
		t.Fatalf("unexpected browser answer: %s", ans)
	}
	// Saved screenshot path must exist on disk.
	idx := strings.Index(ans, "保存到 ")
	path := strings.TrimSpace(strings.TrimSuffix(ans[idx+len("保存到 "):], "～"))
	if b, err := os.ReadFile(path); err != nil || string(b) != "PNGDATA" {
		t.Fatalf("screenshot file missing: %s (%v)", path, err)
	}
	if filepath.Base(path) == "" {
		t.Fatal("empty shot path")
	}
	if _, ok := a.tryBrowserCommand("今天持仓怎么样"); ok {
		t.Fatal("non-browser question must not hit browser path")
	}
	if _, ok := a.tryBrowserCommand("看看 https://example.com"); !ok {
		t.Fatal("open url without 截图 should be handled")
	}
}
