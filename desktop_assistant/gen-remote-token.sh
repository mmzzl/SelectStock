#!/usr/bin/env bash
# Run on the Linux host that runs 8010. Prints a 90-day access token for
# configuring Windows / remote clients. Never copies JWT_SECRET out.
# NOTE: the backend resolves permissions from the account in DB, so this
# token carries the same privileges as that admin account. The assistant
# client itself only performs GET requests; only store the token on trusted
# personal devices and rotate by re-running this script.
set -euo pipefail
ENV_FILE=/data/work/SelectStock/stock_selector_api/.env
/usr/bin/python3 - "$ENV_FILE" <<'PY'
import sys, time, hmac, hashlib, base64, json

env = {}
with open(sys.argv[1]) as f:
    for line in f:
        line = line.strip()
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
secret = env["JWT_SECRET"]
uid = "b6796168ba9f412cbb01d165f11befa9"
b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
body = b64(json.dumps({"sub": "uid:" + uid, "type": "access",
                       "iat": int(time.time()), "exp": int(time.time()) + 90 * 86400},
                      separators=(",", ":")).encode())
sig = b64(hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
print(f"{head}.{body}.{sig}")
PY
