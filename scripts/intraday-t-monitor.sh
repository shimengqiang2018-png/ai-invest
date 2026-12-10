#!/bin/sh
# 在项目local目录保留进程与交易状态，不安装系统服务。
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
RUNTIME="$ROOT/local/intraday-513310"
PIDFILE="$RUNTIME/monitor.pid"
mkdir -p "$RUNTIME"
running() {
    [ -f "$PIDFILE" ] || return 1
    pid=$(cat "$PIDFILE")
    case "$pid" in ''|*[!0-9]*) return 1 ;; esac
    # 受限环境可能禁用ps。使用监控持有的排他锁和锁内PID验证身份，避免误杀复用PID。
    "${PYTHON:-python3}" - "$RUNTIME/monitor.lock" "$pid" <<'PY'
import fcntl, sys
try:
    with open(sys.argv[1], 'a+') as handle:
        handle.seek(0)
        owner = handle.read().strip()
        if owner != sys.argv[2]:
            raise SystemExit(1)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(0)
except OSError:
    pass
raise SystemExit(1)
PY
}
action=${1:-status}
if [ "$#" -gt 0 ]; then shift; fi
case "$action" in
    start)
        if running; then echo "已在运行，PID=$pid"; exit 0; fi
        rm -f "$RUNTIME/stop.request"
        # 独立会话，避免终端退出或父进程结束时连带终止监控。
        new_pid=$("${PYTHON:-python3}" - "$ROOT/modules/etf_workspace/intraday_t_monitor.py" "$RUNTIME" "$@" <<'PY'
from pathlib import Path
import subprocess, sys
runtime = Path(sys.argv[2])
with (runtime / 'monitor.log').open('a') as log:
    proc = subprocess.Popen([sys.executable, sys.argv[1], '--runtime', str(runtime), *sys.argv[3:]],
                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                            start_new_session=True, close_fds=True)
print(proc.pid)
PY
)
        echo "$new_pid" >"$PIDFILE"
        sleep 1
        if running; then echo "已启动 PID=${pid}；日志：$RUNTIME/monitor.log";
        else echo "启动失败，请查看 $RUNTIME/monitor.log" >&2; exit 1; fi
        ;;
    stop)
        if running; then
            if kill "$pid" 2>/dev/null; then echo "已停止 PID=${pid}，成交记录保留";
            else
                touch "$RUNTIME/stop.request"
                echo "当前环境不允许发送进程信号。已写入停止请求；旧版本若未响应，请在你自己的终端执行：kill ${pid}" >&2
                exit 1
            fi
        else echo "当前没有运行中的监控"; fi
        rm -f "$PIDFILE"
        ;;
    status)
        if running; then echo "运行中 PID=$pid"; else echo "未运行"; fi
        "${PYTHON:-python3}" "$ROOT/modules/etf_workspace/intraday_t_monitor.py" --runtime "$RUNTIME" --status
        ;;
    *) echo "用法：sh scripts/intraday-t-monitor.sh start [--notify desktop|console|wecom|feishu|all] | stop | status" >&2; exit 2 ;;
esac
