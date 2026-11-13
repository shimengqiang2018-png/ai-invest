#!/bin/sh
# 仅在服务器使用；公网80/443需由云安全组放行。
set -eu
CERT=/etc/letsencrypt/live/ai-invest-ip/fullchain.pem
if [ ! -f "$CERT" ]; then
    /opt/ai-invest-certbot/bin/certbot certonly --non-interactive --agree-tos \
        --register-unsafely-without-email --preferred-profile shortlived \
        --webroot --webroot-path /var/lib/letsencrypt \
        --ip-address 8.133.225.219 --cert-name ai-invest-ip
else
    /opt/ai-invest-certbot/bin/certbot renew --non-interactive --cert-name ai-invest-ip
fi
# 只有获得证书后才启用登录入口，不用明文HTTP传送访问密码。
install -m 0644 /opt/ai-invest-intraday/current/config/intraday_web_nginx.conf /etc/nginx/conf.d/ai-invest-web.conf
nginx -t
systemctl reload nginx
