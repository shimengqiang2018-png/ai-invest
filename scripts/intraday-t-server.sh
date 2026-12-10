#!/bin/sh
# Linux服务器管理入口；安装到/usr/local/bin/ai-invest-t。
set -eu
APP=/opt/ai-invest-intraday/current
RUNTIME=/var/lib/ai-invest-intraday
action=${1:-status}
if [ "$#" -gt 0 ]; then shift; fi
case "$action" in
    status)
        systemctl is-active ai-invest-intraday.service
        exec runuser -u ai-invest-monitor -- /usr/bin/python3.11 "$APP/modules/etf_workspace/intraday_plan_runner.py" --config "$APP/modules/etf_workspace/config/intraday_513310.json" --runtime "$RUNTIME" --status
        ;;
    buy|sell)
        if [ "$#" -lt 3 ] || [ "$#" -gt 4 ]; then
            echo "用法：ai-invest-t $action 实际成交价 份额 计划编号 [操作编号]（计划编号例如2026-11-12_sh513310）" >&2
            exit 2
        fi
        if [ "$#" -eq 4 ]; then
            exec runuser -u ai-invest-monitor -- /usr/bin/python3.11 "$APP/modules/etf_workspace/intraday_plan_runner.py" --config "$APP/modules/etf_workspace/config/intraday_513310.json" --runtime "$RUNTIME" --fill "$action" --price "$1" --quantity "$2" --plan "$3" --request-id "$4"
        fi
        echo "警告：未提供操作编号，重复执行会重复登记成交。重试同一成交请复用操作编号。" >&2
        exec runuser -u ai-invest-monitor -- /usr/bin/python3.11 "$APP/modules/etf_workspace/intraday_plan_runner.py" --config "$APP/modules/etf_workspace/config/intraday_513310.json" --runtime "$RUNTIME" --fill "$action" --price "$1" --quantity "$2" --plan "$3"
        ;;
    keep-reduction)
        if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
            echo "用法：ai-invest-t keep-reduction 计划编号 [操作编号]" >&2
            exit 2
        fi
        if [ "$#" -eq 2 ]; then
            exec runuser -u ai-invest-monitor -- /usr/bin/python3.11 "$APP/modules/etf_workspace/intraday_plan_runner.py" --config "$APP/modules/etf_workspace/config/intraday_513310.json" --runtime "$RUNTIME" --keep-reduction --plan "$1" --request-id "$2"
        fi
        echo "警告：未提供操作编号，重复执行会重复登记成交。重试同一成交请复用操作编号。" >&2
        exec runuser -u ai-invest-monitor -- /usr/bin/python3.11 "$APP/modules/etf_workspace/intraday_plan_runner.py" --config "$APP/modules/etf_workspace/config/intraday_513310.json" --runtime "$RUNTIME" --keep-reduction --plan "$1"
        ;;
    logs) exec journalctl -u ai-invest-intraday.service -f -o cat ;;
    start|stop|restart) exec systemctl "$action" ai-invest-intraday.service ;;
    *) echo "用法：ai-invest-t status|logs|start|stop|restart|buy 价格 份额 计划编号 [操作编号]|sell 价格 份额 计划编号 [操作编号]|keep-reduction 计划编号 [操作编号]" >&2; exit 2 ;;
esac
