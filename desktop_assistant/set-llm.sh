#!/usr/bin/env bash
# Switch the desktop assistant's LLM between local llama-server and a cloud
# OpenAI-compatible API without editing config.json by hand.
#
# Usage:
#   ./set-llm.sh cloud <chat_completions_url> <model> [api_key]
#       (if api_key omitted, reads SELECTSTOCK_LLM_API_KEY from env)
#   ./set-llm.sh local          # back to local qwen2.5-7B on 127.0.0.1:8190
#   ./set-llm.sh off            # rule-based mode only, no LLM
#   ./set-llm.sh show           # current config (API key masked)
#
# Examples:
#   ./set-llm.sh cloud https://api.deepseek.com/v1/chat/completions deepseek-chat sk-xxx
#   ./set-llm.sh cloud https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions qwen-plus sk-xxx
#   ./set-llm.sh cloud https://open.bigmodel.cn/api/paas/v4/chat/completions glm-4-flash <key>
#   ./set-llm.sh cloud https://api.moonshot.cn/v1/chat/completions moonshot-v1-8k <key>
#   ./set-llm.sh cloud https://api.openai.com/v1/chat/completions gpt-4o-mini sk-xxx
set -euo pipefail

CFG="${XDG_CONFIG_HOME:-$HOME/.config}/selectstock-assistant/config.json"
LOCAL_URL="http://127.0.0.1:8190/v1/chat/completions"
LOCAL_MODEL="qwen2.5-7b"

mkdir -p "$(dirname "$CFG")"
if [ ! -f "$CFG" ]; then
  cat > "$CFG" <<'EOF'
{
  "api_base": "http://127.0.0.1:8010",
  "admin_id": "b6796168ba9f412cbb01d165f11befa9",
  "expanded": false,
  "topmost": true
}
EOF
  chmod 600 "$CFG"
fi

write_cfg() {
  /usr/bin/python3 - "$CFG" "$1" "$2" "$3" <<'PY'
import json, sys
path, url, model, key = sys.argv[1:5]
with open(path, encoding="utf-8") as f:
    cfg = json.load(f)
cfg["llm_url"] = url
cfg["llm_model"] = model
cfg["llm_api_key"] = key
with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
    f.write("\n")
PY
  chmod 600 "$CFG"
}

restart_service() {
  if systemctl --user is-active --quiet selectstock-assistant.service 2>/dev/null; then
    systemctl --user restart selectstock-assistant.service
    echo "restarted selectstock-assistant.service"
  else
    echo "service not running; start with: systemctl --user start selectstock-assistant.service"
  fi
}

test_endpoint() {
  /usr/bin/python3 - "$CFG" <<'PY'
import json, sys, urllib.request, urllib.error
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
url, model, key = cfg.get("llm_url", ""), cfg.get("llm_model", ""), cfg.get("llm_api_key", "")
if not url:
    print("LLM disabled (rule-based mode).")
    sys.exit(0)
body = json.dumps({
    "model": model,
    "messages": [{"role": "user", "content": "回复两个字：在线"}],
    "max_tokens": 16,
    "temperature": 0.3,
}).encode()
headers = {"Content-Type": "application/json"}
if key:
    headers["Authorization"] = "Bearer " + key
req = urllib.request.Request(url, data=body, headers=headers, method="POST")
try:
    with urllib.request.urlopen(req, timeout=45) as r:
        d = json.loads(r.read().decode())
        txt = d["choices"][0]["message"]["content"]
        print("endpoint OK: model=%s reply=%r" % (model, txt.strip()))
except urllib.error.HTTPError as e:
    print("endpoint HTTP %d: %s" % (e.code, e.read().decode()[:300]))
    sys.exit(1)
except Exception as e:
    print("endpoint ERROR: %s" % str(e)[:200])
    sys.exit(1)
PY
}

case "${1:-show}" in
  cloud)
    url="${2:-}"
    model="${3:-}"
    key="${4:-${SELECTSTOCK_LLM_API_KEY:-}}"
    if [ -z "$url" ] || [ -z "$model" ]; then
      echo "usage: $0 cloud <chat_completions_url> <model> [api_key]" >&2
      exit 2
    fi
    write_cfg "$url" "$model" "$key"
    echo "switched to cloud LLM: $model @ $url"
    test_endpoint || echo "WARNING: endpoint check failed; assistant will fall back to local rules until fixed."
    restart_service
    ;;
  local)
    write_cfg "$LOCAL_URL" "$LOCAL_MODEL" ""
    if systemctl --user is-active --quiet selectstock-llm.service 2>/dev/null; then
      echo "selectstock-llm.service already active"
    else
      systemctl --user enable --now selectstock-llm.service || echo "WARNING: could not start local LLM service"
    fi
    echo "switched to local LLM: $LOCAL_MODEL"
    test_endpoint || echo "WARNING: local endpoint check failed; assistant will fall back to local rules."
    restart_service
    ;;
  off)
    write_cfg "" "" ""
    echo "LLM disabled (rule-based mode only)."
    restart_service
    ;;
  show)
    /usr/bin/python3 - "$CFG" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
k = cfg.get("llm_api_key", "")
masked = (k[:6] + "..." + k[-4:]) if k else "(none)"
print("llm_url   :", cfg.get("llm_url") or "(disabled)")
print("llm_model :", cfg.get("llm_model") or "(disabled)")
print("llm_api_key:", masked)
PY
    ;;
  *)
    echo "usage: $0 {cloud <url> <model> [api_key]|local|off|show}" >&2
    exit 2
    ;;
esac
