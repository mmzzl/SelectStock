//go:build advice

package main

import (
	"testing"
)

// Manual end-to-end check against the live 8010 API and kline data:
//   /usr/local/go/bin/go test -tags advice -run TestAdviceWithRealAPI -v
func TestAdviceWithRealAPI(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	cfg := Config{APIBase: "http://127.0.0.1:8010", AdminID: adminUserIDDef}
	a := newAssistant(cfg)
	s := newAPIClient(cfg).poll()
	if !s.APIOnline {
		t.Fatalf("8010 offline: %s", s.LastError)
	}
	out := a.BuildAdvice(&s, "")
	t.Logf("ADVICE:\n%s", out)
	if out == "" {
		t.Fatal("empty advice")
	}
}
