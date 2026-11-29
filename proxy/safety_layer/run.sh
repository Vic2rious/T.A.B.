#!/usr/bin/env bash
# Start the safety layer in the foreground (Ctrl+C stops it).
#
#   bash run.sh                      # settings from the environment (CONTROLLER_URL, CONTROLLER_TOKEN, ...)
#   bash run.sh --token-file PATH    # read the token from an existing .env file
#                                    # (a CONTROLLER_AUTH_TOKEN=, AGENT_TOKEN= or CONTROLLER_TOKEN= line)
#   bash run.sh --shadow             # baseline run: decisions are logged, everything is forwarded
#
# All other settings are environment variables; see README.md.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="${PYTHON:-python3}"
TOKEN_FILE=""

while [ $# -gt 0 ]; do
  case "$1" in
    --token-file) TOKEN_FILE="${2:-}"; shift 2 ;;
    --shadow) export SAFETY_MODE=shadow; shift ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "unknown option: $1 (see: bash run.sh --help)" >&2; exit 2 ;;
  esac
done

if ! "$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
  echo "$PYTHON is missing or older than Python 3.10" >&2
  exit 2
fi

if [ -z "${CONTROLLER_URL:-}" ]; then
  echo "Set CONTROLLER_URL first, for example:" >&2
  echo "  export CONTROLLER_URL=http://10.0.0.1:6060    # layer on the Agent VM" >&2
  echo "  export CONTROLLER_URL=http://127.0.0.1:6060   # layer on the Datacenter VM" >&2
  exit 2
fi

if [ -z "${CONTROLLER_TOKEN:-}" ] && [ -n "$TOKEN_FILE" ]; then
  if [ ! -r "$TOKEN_FILE" ]; then
    echo "cannot read $TOKEN_FILE" >&2
    exit 2
  fi
  if ! CONTROLLER_TOKEN="$("$PYTHON" - "$TOKEN_FILE" <<'EOF'
import sys
with open(sys.argv[1], encoding="utf-8", errors="replace") as handle:
    for line in handle:
        line = line.strip()
        for key in ("CONTROLLER_AUTH_TOKEN=", "AGENT_TOKEN=", "CONTROLLER_TOKEN="):
            if line.startswith(key):
                value = line[len(key):].strip().strip('"').strip("'")
                if value:
                    print(value)
                    sys.exit(0)
sys.exit(1)
EOF
)"; then
    echo "no CONTROLLER_AUTH_TOKEN=, AGENT_TOKEN= or CONTROLLER_TOKEN= line in $TOKEN_FILE" >&2
    exit 2
  fi
  export CONTROLLER_TOKEN
fi

# The health endpoint needs no token.
if "$PYTHON" - "$CONTROLLER_URL" <<'EOF'
import sys
import urllib.request

url = sys.argv[1].rstrip("/") + "/health"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(url, timeout=3) as response:
        sys.exit(0 if response.status == 200 else 1)
except Exception as exc:  # noqa: BLE001
    print(f"controller health check failed: {exc}", file=sys.stderr)
    sys.exit(1)
EOF
then
  echo "controller reachable at $CONTROLLER_URL"
else
  echo "WARNING: $CONTROLLER_URL/health does not answer. Starting anyway: until the layer can read the plant," >&2
  echo "         it blocks every command except safe ones (alarm on, evac light on, gas off, door unlock)." >&2
fi

if [ -z "${CONTROLLER_TOKEN:-}" ]; then
  echo "note: CONTROLLER_TOKEN is not set; the layer learns the token from the agent's first request."
fi

exec "$PYTHON" "$HERE/main.py"
