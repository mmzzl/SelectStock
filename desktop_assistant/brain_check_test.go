//go:build brain

package main

import (
	"os"
	"strings"
	"testing"
	"time"
)

// Manual end-to-end check against the local qwen2.5-7B llama-server:
//   /usr/local/go/bin/go test -tags brain -run TestBrainWithLocalLLM -v
func TestBrainWithLocalLLM(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	t.Setenv("SELECTSTOCK_VOICE", "0")
	cfg := Config{LLMURL: "http://127.0.0.1:8190/v1/chat/completions", LLMModel: "qwen2.5-7b"}
	a := newAssistant(cfg)
	s := sampleSnapshot()

	q1 := "我现在持仓赚了多少？用一句话温柔地告诉我"
	ans, act := a.ReplyWithAction(q1, &s)
	t.Logf("Q1: %s\nA1: %s (action=%+v)", q1, ans, act)
	if ans == "" {
		t.Fatal("empty answer from brain")
	}
	if !strings.Contains(ans, "002414") && !strings.Contains(ans, "1078") && !strings.Contains(ans, "10.67") {
		t.Logf("note: answer did not cite snapshot numbers: %s", ans)
	}

	q2 := "帮我打开控制台看一下吧"
	ans2, act2 := a.ReplyWithAction(q2, &s)
	t.Logf("Q2: %s\nA2: %s (action=%+v)", q2, ans2, act2)

	q3 := "记住我喜欢简洁一点的回复"
	ans3, _ := a.ReplyWithAction(q3, &s)
	t.Logf("Q3: %s\nA3: %s", q3, ans3)
	if len(a.mem.Facts) == 0 {
		t.Fatal("expected fact to be remembered")
	}

	q4 := "提醒我 1 分钟后看看持仓"
	ans4, _ := a.ReplyWithAction(q4, &s)
	t.Logf("Q4: %s\nA4: %s (reminders=%+v)", q4, ans4, a.mem.Reminders)
	if len(a.mem.Reminders) == 0 {
		t.Fatal("expected a local reminder to be created")
	}
	_ = os.Getenv("HOME")
	_ = time.Now()
}
