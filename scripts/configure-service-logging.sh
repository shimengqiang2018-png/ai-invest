#!/bin/sh
# Server-side installer: create /data/log/ai-invest, grant systemd sandboxes
# write access, and prune dated files older than the newest three days.
#
# Run as root on the AI Invest server. Configuration is applied immediately;
# deletion only happens with --apply, and journald is only touched with
# --vacuum-journal. Restarting long-running units is opt-in via --restart.
set -eu

log_root=/data/log/ai-invest
service_user=ai-invest-monitor
keep_days=3
apply=0
vacuum=0
restart=0

usage() {
    echo "usage: sh configure-service-logging.sh [--apply] [--vacuum-journal] [--restart]" >&2
}

for arg in "$@"; do
    case "$arg" in
        --apply) apply=1 ;;
        --vacuum-journal) vacuum=1 ;;
        --restart) restart=1 ;;
        -h|--help) usage; exit 0 ;;
        *) usage; exit 2 ;;
    esac
done

if [ "$(id -u)" -ne 0 ]; then
    echo "must run as root" >&2
    exit 2
fi

if ! id "$service_user" >/dev/null 2>&1; then
    echo "service user $service_user does not exist" >&2
    exit 2
fi

install -d -m 0750 -o "$service_user" -g "$service_user" "$log_root"
chown "$service_user:$service_user" "$log_root"
chmod 0750 "$log_root"
cat >/etc/tmpfiles.d/ai-invest-logs.conf <<EOF
d $log_root 0750 $service_user $service_user -
EOF
chmod 0644 /etc/tmpfiles.d/ai-invest-logs.conf
systemd-tmpfiles --create /etc/tmpfiles.d/ai-invest-logs.conf

# Drop-ins add only the log path, so unit bodies and existing ReadWritePaths
# stay owned by the regular deployment process. Missing units are skipped.
units="ai-invest-web ai-invest-intraday ai-invest-analysis ai-invest-review \
ai-invest-live-quotes ai-invest-live-tail-prepare ai-invest-live-tail-snapshot \
ai-invest-live-tail-signal ai-invest-overnight-five \
ai-invest-overnight-update ai-invest-recent-one ai-invest-market-history \
ai-invest-market-history-backfill ai-invest-intraday-replan \
ai-invest-production-guard"
for unit in $units; do
    if ! systemctl cat "$unit.service" >/dev/null 2>&1; then
        echo "skip $unit.service: not installed"
        continue
    fi
    install -d -m 0755 "/etc/systemd/system/$unit.service.d"
    cat >"/etc/systemd/system/$unit.service.d/10-ai-invest-log.conf" <<EOF
[Service]
Environment=AI_INVEST_LOG_ROOT=$log_root
ReadWritePaths=$log_root
EOF
    chmod 0644 "/etc/systemd/system/$unit.service.d/10-ai-invest-log.conf"
    echo "configured $unit.service"
done
systemctl daemon-reload

if [ -f /opt/ai-invest-intraday/current/tools/service_logging.py ]; then
    if [ "$apply" -eq 1 ]; then
        (cd /opt/ai-invest-intraday/current && \
            /usr/bin/python3.11 -m tools.service_logging \
                --root "$log_root" --keep-days "$keep_days" --apply)
    else
        echo "dry run: no dated files deleted; re-run with --apply to prune"
        (cd /opt/ai-invest-intraday/current && \
            /usr/bin/python3.11 -m tools.service_logging \
                --root "$log_root" --keep-days "$keep_days")
    fi
else
    echo "service_logging.py is not deployed yet; log directory and units are configured" >&2
fi

if [ "$vacuum" -eq 1 ]; then
    journalctl --vacuum-time="${keep_days}d"
fi

if [ "$restart" -eq 1 ]; then
    systemctl try-restart ai-invest-web.service ai-invest-live-quotes.service
fi

echo "log root: $log_root (retention: newest $keep_days daily files per service)"
