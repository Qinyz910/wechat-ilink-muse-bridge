#!/usr/bin/env bash
# Warm wait (thin wrapper around `ilink.py warm-wait`):
# 低延迟热态守候（默认 1.0s 检测 pending、每 10s 刷新心跳），无 jq 依赖。
# 输出与既有契约一致：NEW_MESSAGES / IDLE_TIMEOUT / TOTAL_CAP。
set -euo pipefail

export ILINK_DATA_DIR="${ILINK_DATA_DIR:-$HOME/wechat-ilink-data}"
export ILINK_HOOK_STATE_DIR="${ILINK_HOOK_STATE_DIR:-${ILINK_HOOK_STATE:-$HOME/hooks/state}}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_CLIENT="$(cd "$SCRIPT_DIR/../.." 2>/dev/null && pwd)/ilink.py"
if [ -n "${ILINK_CLIENT:-}" ]; then
  CLIENT="$ILINK_CLIENT"
elif [ -f "$ILINK_DATA_DIR/ilink.py" ]; then
  CLIENT="$ILINK_DATA_DIR/ilink.py"
else
  CLIENT="$REPO_CLIENT"
fi

exec python3 "$CLIENT" warm-wait
