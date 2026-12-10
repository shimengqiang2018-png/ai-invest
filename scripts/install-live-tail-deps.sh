#!/bin/sh
# Root bootstrap for live-tail's offline XLS conversion and verified SW TLS chain.
# The AIA certificate is an intermediate, verified against public roots before use.
set -eu
[ "$(id -u)" = 0 ] || { echo 'Run as root'; exit 1; }
python=${LIVE_TAIL_BOOTSTRAP_PYTHON:-/opt/ai-invest-market-history/venv/bin/python}
deps=/opt/ai-invest-live-tail-deps
install -d -m 0755 "$deps"
"$python" -m pip install --disable-pip-version-check --target "$deps" xlrd==2.0.2 certifi==2026.11.20
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT HUP INT TERM
curl --fail --silent --show-error --max-time 15 \
  http://cacerts.digicert.cn/GeoTrustG2TLSCNRSA4096SHA2562022CA1.crt \
  -o "$scratch/intermediate.der"
openssl x509 -inform DER -in "$scratch/intermediate.der" -out "$scratch/intermediate.pem"
openssl verify -CAfile "$deps/certifi/cacert.pem" "$scratch/intermediate.pem"
cat "$deps/certifi/cacert.pem" "$scratch/intermediate.pem" > "$scratch/market-ca-bundle.pem"
install -o root -g root -m 0644 "$scratch/market-ca-bundle.pem" "$deps/market-ca-bundle.pem"
echo 'Live-tail XLS dependency and verified CA chain ready'
