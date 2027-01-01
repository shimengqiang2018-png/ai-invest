#!/bin/sh
# Install ETF DBP systemd units and nginx route on the production server (run as root).
set -eu
RELEASE=${1:-/opt/ai-invest-intraday/current}
[ "$(id -u)" = "0" ] || { echo "must run as root" >&2; exit 1; }
UNIT_SRC="$RELEASE/config/systemd"
BACKUP="/root/ai-invest-dbp-units-$(date +%Y%m%d%H%M%S)"
mkdir -p "$BACKUP"
install -d -o ai-invest-monitor -g ai-invest-monitor -m 750 /var/lib/ai-invest-dbp
if [ ! -f /etc/ai-invest-dbp.env ]; then
  umask 077
  printf '%s\n' 'ETF_DBP_NOTIFY_ENABLE=0' 'ETF_DBP_NOTIFY_CHANNELS=' > /etc/ai-invest-dbp.env
  chmod 600 /etc/ai-invest-dbp.env
fi
for unit in ai-invest-dbp-web.service ai-invest-dbp-plan.service ai-invest-dbp-plan.timer \
            ai-invest-dbp-open.service ai-invest-dbp-open.timer \
            ai-invest-dbp-followup.service ai-invest-dbp-followup.timer \
            ai-invest-dbp-close.service ai-invest-dbp-close.timer ai-invest-dbp-audit.service ai-invest-dbp-audit.timer ai-invest-dbp-alerts.service ai-invest-dbp-prefetch.service ai-invest-dbp-prefetch.timer ai-invest-dbp-shadow.service ai-invest-dbp-shadow.timer; do
  if [ -f "/etc/systemd/system/$unit" ]; then cp -a "/etc/systemd/system/$unit" "$BACKUP/"; fi
  install -m 644 "$UNIT_SRC/$unit" "/etc/systemd/system/$unit"
  # Retire the old DBP-only release path override; all units now follow the unified main release.
  dropin="/etc/systemd/system/$unit.d/90-paper-only.conf"
  if [ -f "$dropin" ]; then
    cp -a "$dropin" "$BACKUP/$unit.90-paper-only.conf"
    printf '%s\n' '[Service]' 'UnsetEnvironment=ETF_DBP_NOTIFY_ENABLE ETF_DBP_NOTIFY_CHANNELS' > "$dropin"
  fi
done
systemctl daemon-reload
systemctl enable --now ai-invest-dbp-web.service ai-invest-dbp-alerts.service
systemctl enable --now ai-invest-dbp-plan.timer ai-invest-dbp-open.timer \
  ai-invest-dbp-followup.timer ai-invest-dbp-close.timer ai-invest-dbp-audit.timer ai-invest-dbp-prefetch.timer \
  ai-invest-dbp-shadow.timer
if [ -f /etc/nginx/conf.d/ai-invest-web.conf ]; then
  cp -a /etc/nginx/conf.d/ai-invest-web.conf "$BACKUP/ai-invest-web.conf"
  install -m 644 "$RELEASE/config/intraday_web_nginx.conf" /etc/nginx/conf.d/ai-invest-web.conf
  if ! nginx -t; then cp -a "$BACKUP/ai-invest-web.conf" /etc/nginx/conf.d/ai-invest-web.conf; exit 1; fi
  systemctl reload nginx
fi
echo "installed DBP units; backup: $BACKUP"
