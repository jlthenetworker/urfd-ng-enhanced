#!/usr/bin/env bash
# Automated HTTPS install acceptance against a LOCAL Pebble ACME server.
# Disposable fresh Ubuntu 24.04 host ONLY (GitHub-hosted runner or LXD container).
# Exercises: --install --https wizard path, webroot HTTP-01 issuance, TLS dashboard,
# HTTP->HTTPS redirect, WSS Origin policy, forced renewal + deploy hook reload,
# private listener exposure. It does NOT prove public DNS/Let's Encrypt issuance.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "root required"; exit 1; }
if ! { [ "${GITHUB_ACTIONS:-}" = true ] && [ "${RUNNER_ENVIRONMENT:-}" = github-hosted ]; } &&
   ! { [ "${URF_DISPOSABLE_CONTAINER:-}" = DESTROY-AFTER-TEST ] && systemd-detect-virt --container -q; }; then
  echo "Disposable GitHub-hosted runner or acknowledged disposable container only"; exit 1
fi
HOST=urf-review.test
W=$(mktemp -d /root/pebble.XXXX)
pass() { echo "[PASS] $*"; }
cd "$(dirname "$0")/.."

grep -q " $HOST\$" /etc/hosts || echo "127.0.0.1 $HOST" >> /etc/hosts
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=localhost \
  -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" -keyout "$W/key.pem" -out "$W/cert.pem" 2>/dev/null
cat > "$W/pebble.json" <<EOF
{"pebble":{"listenAddress":"127.0.0.1:14000","managementListenAddress":"127.0.0.1:15000",
"certificate":"$W/cert.pem","privateKey":"$W/key.pem","httpPort":80,"tlsPort":5001,
"ocspResponderURL":"","externalAccountBindingRequired":false}}
EOF
PEBBLE_VA_NOSLEEP=1 PEBBLE_WFE_NONCEREJECT=0 nohup pebble -config "$W/pebble.json" > "$W/pebble.log" 2>&1 &
for i in $(seq 30); do curl -sk https://127.0.0.1:14000/dir >/dev/null && break; sleep 1; done
mkdir -p /etc/letsencrypt
printf 'server = https://127.0.0.1:14000/dir\n' > /etc/letsencrypt/cli.ini
export REQUESTS_CA_BUNDLE="$W/cert.pem"
# Trust the Pebble root for the installer's normal (verifying) TLS check only in this process tree.
curl -s --cacert "$W/cert.pem" https://127.0.0.1:15000/roots/0 > "$W/root.pem"
cat /etc/ssl/certs/ca-certificates.crt "$W/root.pem" > "$W/bundle.pem"
export SSL_CERT_FILE="$W/bundle.pem"

PUBLIC=${URF_TEST_PUBLIC_RADIO:-0}
if [ "$PUBLIC" = 1 ]; then
  # Advertised external address only; listeners bind 0.0.0.0. Never printed.
  EXT=${URF_TEST_PUBLIC_IP:-$(curl -s --max-time 10 https://api.ipify.org)}
  printf 'URF999\nABC\nM17,YSF,MMDVM\n%s\nsysop@%s\n%s\nINSTALL ON FRESH VM\n' "$HOST" "$HOST" "$EXT" \
    | ./setup.sh --install --https --public-radio 2>&1 | sed "s/$EXT/<public-ip>/g"
else
  printf 'URF999\nABC\nM17,YSF,MMDVM\n%s\nsysop@%s\nINSTALL ON FRESH VM\n' "$HOST" "$HOST" \
    | ./setup.sh --install --https 2>&1
fi | grep -E '^\[PASS\]|Public dashboard|Public UDP|Stopped|Error' || true
systemctl is-active urfd-ng urf-review-web urf-config-supervisor
test -f /etc/letsencrypt/live/$HOST/fullchain.pem
pass "Wizard --install --https completed with webroot issuance"

curl -sf --cacert "$W/bundle.pem" "https://$HOST/" | grep -q 'js/admin.js'
pass "HTTPS dashboard served with verifying TLS"
code=$(curl -s -o /dev/null -w '%{http_code} %{redirect_url}' "http://$HOST/x")
[ "$code" = "301 https://$HOST/x" ]; pass "HTTP redirects to HTTPS ($code)"
curl -s -o /dev/null -w '%{http_code}' "http://$HOST/.well-known/acme-challenge/none" | grep -q 404
pass "ACME challenge location served from webroot (404 for absent token)"

ws() { # $1 = Origin header or empty
  local hdr=(); [ -n "$1" ] && hdr=(-H "Origin: $1")
  curl -s -o /dev/null -w '%{http_code}' --http1.1 --max-time 5 --cacert "$W/bundle.pem" "${hdr[@]}" \
    -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' \
    -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' "https://$HOST/ws" || true
}
[ "$(ws "https://$HOST")" = 101 ]; pass "WSS upgrade with same Origin -> 101"
[ "$(ws "https://evil.example")" = 403 ]; pass "WSS cross-origin -> 403"
[ "$(ws "")" = 403 ]; pass "WSS missing Origin -> 403"

serial() { echo | openssl s_client -connect 127.0.0.1:443 -servername $HOST 2>/dev/null | openssl x509 -noout -serial; }
s1=$(serial)
certbot renew --cert-name $HOST --force-renewal --no-random-sleep-on-renew --non-interactive >/dev/null 2>&1
s2=$s1
for i in $(seq 15); do s2=$(serial); [ "$s1" != "$s2" ] && break; sleep 1; done   # reload is asynchronous
[ -n "$s1" ] && [ "$s1" != "$s2" ]; pass "Forced renewal + deploy hook reloaded nginx (serial changed)"

# Exposure: only 80/443 public from the web unit; internal listeners loopback-only.
ss -H -lnt | awk '{print $4}' | sort -u > "$W/tcp.txt"
for p in 8080 10101 10102; do
  ! grep -E "(^|[^0-9.])(0\.0\.0\.0|\*|\[::\]):$p\$" "$W/tcp.txt"
  grep -q "^127.0.0.1:$p\$" "$W/tcp.txt"
done
pass "Admin 10101, WebSocket 10102, HTTP 8080 bound to loopback only"
if [ "$PUBLIC" = 1 ]; then
  for p in 17000 42000 62030; do ss -H -lnu | awk '{print $4}' | grep -qx "0.0.0.0:$p"; done
  for p in 30001 20001 30051 8880 10017 41000 41400; do ! ss -H -lnu | awk '{print $4}' | grep -qE ":$p\$"; done
  pass "Selected radio protocols on 0.0.0.0 (M17/YSF/MMDVM); unselected protocols not listening"
  IP=$(ip -4 -o route get 1.1.1.1 | sed -E 's/.* src ([0-9.]+).*/\1/')
  python3 tests/protocol_smoke.py --host "$IP" --permissions
  pass "Protocol smoke over non-loopback interface address"
else
  ss -H -lnu | awk '{print $4}' | grep -vE '^(127\.|\[::1\]|\[::ffff:127)' | grep -E ':(17000|42000|62030)$' && exit 1 || true
  pass "Radio listeners private (no --public-radio)"
  python3 tests/protocol_smoke.py --permissions
fi

pkill -f "pebble -config $W/pebble.json" || true
echo "HTTPS-ACCEPTANCE-OK"
