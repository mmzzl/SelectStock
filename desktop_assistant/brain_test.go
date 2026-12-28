package main

import (
	"encoding/json"
	"os"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestParseDecision(t *testing.T) {
	cases := []string{
		`{"tool":"get_state","args":{},"reply":"我看一眼账本～"}`,
		"```json\n{\"tool\":\"\",\"reply\":\"你好呀～\"}\n```",
		"前面的说明 {\"tool\":\"speak\",\"args\":{\"text\":\"你好\"},\"reply\":\"好的\"}",
	}
	wantTools := []string{"get_state", "", "speak"}
	for i, raw := range cases {
		d, err := parseDecision(raw)
		if err != nil {
			t.Fatalf("case %d: %v", i, err)
		}
		if d.Tool != wantTools[i] || d.Reply == "" {
			t.Fatalf("case %d: got %+v", i, d)
		}
	}
	if _, err := parseDecision("not json"); err == nil {
		t.Fatal("expected parse error")
	}
}

func TestToolWhitelist(t *testing.T) {
	for _, tool := range []string{"get_state", "get_order", "get_ledger", "open_console", "set_reminder", "speak"} {
		if !allowedTools[tool] {
			t.Fatalf("tool %s should be allowed", tool)
		}
	}
	for _, forbidden := range []string{"buy", "sell", "place_order", "modify_book", "write_ledger", "transfer"} {
		if allowedTools[forbidden] {
			t.Fatalf("tool %s must NOT be allowed", forbidden)
		}
	}
}

func TestParseDueAt(t *testing.T) {
	if got := parseDueAt("1分钟后"); got == "" {
		t.Fatal("expected relative minute to parse")
	} else {
		parsed, _ := time.Parse(time.RFC3339, got)
		if !parsed.After(time.Now()) || parsed.After(time.Now().Add(2*time.Minute)) {
			t.Fatalf("unexpected due time %s", got)
		}
	}
	if got := parseDueAt("2小时后"); got == "" {
		t.Fatal("expected relative hour to parse")
	}
	// Stale / hallucinated dates must be rejected.
	if got := parseDueAt("2023-10-20T14:05:00+08:00"); got != "" {
		t.Fatalf("stale date should be rejected, got %s", got)
	}
	future := time.Now().Add(10 * time.Minute).Format(time.RFC3339)
	if got := parseDueAt(future); got != future {
		t.Fatalf("future RFC3339 should round-trip, got %s", got)
	}
}

func TestMemoryPromptAndMood(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	m := &Memory{Persona: defaultPersona}
	m.remember("记住我关注002414", "好的，记下啦～")
	if len(m.Facts) != 1 || !strings.Contains(m.Facts[0], "002414") {
		t.Fatalf("fact not stored: %+v", m.Facts)
	}
	s := sampleSnapshot()
	p := m.systemPrompt(&s, builtinRuleDigest())
	for _, key := range []string{"真源规则", "实时快照", "长期记忆", "白名单", "严禁"} {
		if !strings.Contains(p, key) {
			t.Fatalf("system prompt missing %q", key)
		}
	}
	if mood := m.mood(&s, builtinRuleDigest()); !strings.Contains(mood, "开心") {
		t.Fatalf("unexpected mood: %s", mood)
	}
}

// Cloud OpenAI-compatible APIs (DeepSeek / Qwen / Zhipu / Moonshot / OpenAI)
// authenticate with Bearer token. Verify the header is sent and config/env flow.
func TestBrainCloudAPIKey(t *testing.T) {
	var gotAuth, gotModel string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("Authorization")
		var body struct {
			Model string `json:"model"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		gotModel = body.Model
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"choices":[{"message":{"content":"{\"tool\":\"\",\"reply\":\"你好呀～\"}"}}]}`))
	}))
	defer srv.Close()

	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	t.Setenv("SELECTSTOCK_LLM_API_KEY", "")
	t.Setenv("OPENAI_API_KEY", "")
	cfg := loadConfig()
	cfg.LLMURL = srv.URL
	cfg.LLMModel = "deepseek-chat"
	cfg.LLMAPIKey = "sk-test-key"
	b := newBrain(&Memory{Persona: defaultPersona}, builtinRuleDigest(), cfg)
	s := sampleSnapshot()
	ans, act := b.Reply("你好", &s)
	if gotAuth != "Bearer sk-test-key" {
		t.Fatalf("expected Bearer header, got %q", gotAuth)
	}
	if gotModel != "deepseek-chat" {
		t.Fatalf("expected model deepseek-chat, got %q", gotModel)
	}
	if !strings.Contains(ans, "你好呀") || act != nil {
		t.Fatalf("unexpected reply %q action %+v", ans, act)
	}

	// Without a key (local llama-server), no Authorization header is sent.
	cfg.LLMAPIKey = ""
	b2 := newBrain(&Memory{Persona: defaultPersona}, builtinRuleDigest(), cfg)
	_, _ = b2.Reply("你好", &s)
	if gotAuth != "" {
		t.Fatalf("local endpoint should not send Authorization, got %q", gotAuth)
	}
}

func TestSaveConfigPreservesExternalLLMFields(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	t.Setenv("SELECTSTOCK_LLM_URL", "")
	t.Setenv("SELECTSTOCK_LLM_MODEL", "")
	t.Setenv("SELECTSTOCK_LLM_API_KEY", "")
	t.Setenv("OPENAI_API_KEY", "")
	cfg := loadConfig()
	cfg.X, cfg.Y = 100, 200
	saveConfig(cfg)

	// External script edits config.json while the GUI instance is running.
	cloud := loadConfig()
	cloud.LLMURL = "https://api.example.com/v1/chat/completions"
	cloud.LLMModel = "cloud-model"
	cloud.LLMAPIKey = "sk-cloud"
	b, _ := json.Marshal(cloud)
	_ = os.WriteFile(configPath(), b, 0600)

	// Running instance persists its own UI state on move/close.
	cfg.X, cfg.Y = 300, 400
	saveConfig(cfg)
	got := loadConfig()
	if got.X != 300 || got.Y != 400 {
		t.Fatalf("UI position not saved: %+v", got)
	}
	if got.LLMURL != cloud.LLMURL || got.LLMModel != cloud.LLMModel || got.LLMAPIKey != "sk-cloud" {
		t.Fatalf("external LLM config was clobbered: %+v", got)
	}
}

func TestLoadConfigLLMAPIKeyEnv(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	t.Setenv("SELECTSTOCK_LLM_API_KEY", "sk-from-env")
	cfg := loadConfig()
	if cfg.LLMAPIKey != "sk-from-env" {
		t.Fatalf("env key not loaded: %q", cfg.LLMAPIKey)
	}
	t.Setenv("SELECTSTOCK_LLM_API_KEY", "")
	t.Setenv("OPENAI_API_KEY", "sk-openai-compat")
	if got := loadConfig().LLMAPIKey; got != "sk-openai-compat" {
		t.Fatalf("OPENAI_API_KEY fallback failed: %q", got)
	}
}
