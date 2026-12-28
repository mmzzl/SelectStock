#!/usr/bin/env bash
# Build both Linux and Windows binaries of the SelectStock desktop assistant.
set -euo pipefail
cd "$(dirname "$0")"

GO=/usr/local/go/bin/go
export GOPROXY=off

echo "[1/3] Linux amd64..."
CGO_ENABLED=0 "$GO" build -o selectstock-assistant .

echo "[2/3] Windows amd64..."
GOOS=windows GOARCH=amd64 CGO_ENABLED=0 "$GO" build -o selectstock-assistant.exe .

echo "[3/3] Stage Windows package..."
mkdir -p dist/windows
cp selectstock-assistant.exe dist/windows/
cp /data/work/SelectStock/config/paper_book_rules.json dist/windows/
cp install-windows.ps1 dist/windows/ 2>/dev/null || true
cat > dist/windows/config.example.json <<'EOF'
{
  "api_base": "https://www.luro.uno",
  "admin_id": "b6796168ba9f412cbb01d165f11befa9",
  "token": "PASTE_90D_TOKEN_FROM_HOST",
  "console_url": "https://www.luro.uno",
  "llm_url": "",
  "llm_model": "",
  "llm_api_key": "",
  "voice": false,
  "daily": true,
  "expanded": false,
  "topmost": true,
  "mcp_servers": {
    "browser": {
      "command": "C:\\SelectStock\\browser-mcp\\browser-mcp.exe",
      "deny_tools": ["browser_upload"],
      "timeout_sec": 60
    },
    "em": {
      "command": "C:\\SelectStock\\eastmoney-mcp\\eastmoney-mcp.exe",
      "deny_tools": ["em_place_order", "em_cancel_order"],
      "timeout_sec": 120,
      "max_result_runes": 2200
    }
  },
  "em_monitor": {
    "enabled": true,
    "interval_min": 5,
    "off_hours_interval_min": 30,
    "alert_pct": 3,
    "pnl_step_pct": 5
  }
}
EOF
ls -lh selectstock-assistant dist/windows/
echo "Done."
