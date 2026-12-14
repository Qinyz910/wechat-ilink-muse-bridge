#!/usr/bin/env bash
# iLink 微信分身：长轮询收消息（Muse hook 薄壳版）
# 队列状态机、崩溃回收、commit 待提交账本、告警闭环、单实例锁与共享驱动锁
# 均由 ilink_core/engine.py 统一实现；本脚本每轮仅调用一次 `ilink.py hook-tick`
# （无需 jq，也免去多轮 Python 冷启动），再将动作转调 $HATCH_HOOK_RUNTIME
# 提供的 log / silent / wake 函数。
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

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

# 120s 硬超时封顶，防止极端网络或媒体批次长期拖住 hook 槽位；保留 stderr 首行便于排障。
err_file="$(mktemp -t ilink-watch-err.XXXXXX)"
trap 'rm -f "$err_file"' EXIT
rc=0
out=$(timeout 120 python3 "$CLIENT" hook-tick --format shell 2>"$err_file") || rc=$?
if [ "$rc" -ne 0 ] && [ -z "$out" ]; then
  err_line="$(head -n 1 "$err_file" 2>/dev/null || true)"
  [ -n "$err_line" ] && log "hook-tick stderr: ${err_line:0:200}"
  silent "hook-tick failed (exit $rc)"
  exit 0
fi
[ -n "$out" ] || exit 0

while IFS=$'\t' read -r op arg1 arg2; do
  case "$op" in
    LOG)
      log "$arg1"
      ;;
    WAKE)
      wake "$arg1" "$arg2"
      ;;
    SILENT)
      silent "$arg1"
      ;;
  esac
done <<< "$out"
