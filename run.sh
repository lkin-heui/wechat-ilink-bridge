#!/usr/bin/env bash
# wechat-bridge launcher: prefer the local .venv python (has segno), else system python3.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -x "$DIR/.venv/bin/python" ]; then
  PY="$DIR/.venv/bin/python"
else
  PY="$(command -v python3)"
fi
exec "$PY" "$DIR/wechat_bridge.py" "$@"
