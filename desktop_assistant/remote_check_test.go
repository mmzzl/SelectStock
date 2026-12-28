//go:build remote

package main

import (
	"os"
	"testing"
)

// Manual integration check against the remote domain:
//   SELECTSTOCK_API_TOKEN="$(./gen-remote-token.sh)" \
//     /usr/local/go/bin/go test -tags remote -run TestRemoteDomain -v
func TestRemoteDomain(t *testing.T) {
	tok := os.Getenv("SELECTSTOCK_API_TOKEN")
	if tok == "" {
		t.Skip("set SELECTSTOCK_API_TOKEN to run the remote check")
	}
	c := newAPIClient(Config{
		APIBase: "https://www.luro.uno",
		Token:   tok,
		AdminID: adminUserIDDef,
	})
	var st PaperState
	if err := c.get("/api/v1/paper-book/state", &st); err != nil {
		t.Fatalf("remote domain call failed: %v", err)
	}
	t.Logf("remote OK: cash=%.2f holding=%s qty=%d", st.Cash, st.Holding.Code, st.Holding.Qty)
}
