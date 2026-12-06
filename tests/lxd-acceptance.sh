#!/usr/bin/env bash
# Mirror of .github/workflows/ubuntu-review.yml inside a disposable LXD container.
# Usage: tests/lxd-acceptance.sh STAGE...
# Stages: reset push regress js install update testbin native smoke maint https uninstall
# Example: C=urf-t1 tests/lxd-acceptance.sh reset push regress install update testbin native smoke maint uninstall
#          C=urf-t2 PUBLIC=1 tests/lxd-acceptance.sh reset push https
# Never point C at a production system; containers are destroyed/restored freely.
set -euo pipefail
C=${C:-urf-t1}   # existing LXD container with snapshot "base" (fresh Ubuntu 24.04 + prerequisites)
HERE=${TMPDIR:-/tmp}
SRC=$(cd "$(dirname "$0")/.." && pwd)
X() { lxc exec "$C" --env URF_DISPOSABLE_CONTAINER=DESTROY-AFTER-TEST --env PUBLIC=${PUBLIC:-0} -- bash -c "cd /root/p && $1"; }
for s in "$@"; do
  echo "=== STAGE $s ($(date -u +%H:%M:%S))"
  case $s in
    reset) lxc restore "$C" base 2>/dev/null || { lxc delete -f "$C"; lxc copy ${BASE:-urf-t1}/base "$C"; lxc start "$C"; }; sleep 5; lxc exec "$C" -- systemctl is-system-running --wait || true ;;
    push) tar -C "$SRC" --exclude=.git -czf "$HERE/p.tgz" . && lxc exec "$C" -- rm -rf /root/p && lxc exec "$C" -- mkdir -p /root/p \
          && lxc file push "$HERE/p.tgz" "$C/root/p.tgz" && lxc exec "$C" -- tar -C /root/p -xzf /root/p.tgz ;;
    regress) X "python3 -m unittest discover -s tests -v 2>&1 | tail -n 25; ! python3 -m unittest discover -s tests 2>&1 | grep -E 'skipped'" ;;
    js) X "node --check source/dashboard/js/admin.js && node --check source/dashboard/js/dashboard.js && echo JS-OK" ;;
    install) X "printf 'URF999\nABC\nM17,YSF,MMDVM\nINSTALL ON FRESH VM\n' | ./setup.sh --install 2>&1 | grep -v -E '^(g\+\+|\s)' | tail -n 30" ;;
    update) X "systemctl is-active urfd-ng urf-review-web urf-config-supervisor && sha256sum /usr/local/etc/urfd-ng/urfd.ini > /root/ini.sha && printf 'UPDATE REVIEW VM\n' | ./update.sh --apply 2>&1 | grep -v -E '^(g\+\+|\s)' | tail -n 15 && sha256sum -c /root/ini.sha" ;;
    testbin) X "rm -rf /root/tg && cp -r source/reflector /root/tg && cp source/config/urfd.mk /root/tg/urfd.mk && make -s -C /root/tg -j2 DHT=false CRED_SQLITE=false CRED_MYSQL=false CRED_PGSQL=false ACTIVATION_TEST_GATE=true urfd 2>&1 | tail -5 && install -m 0700 /root/tg/urfd /root/urfd-testgate && echo TESTBIN-OK" ;;
    native) X "URF_ACTIVATION_TEST_BINARY=\$( [ -x /root/urfd-testgate ] && echo /root/urfd-testgate ) python3 tests/native_activation_acceptance.py && sha256sum -c /root/ini.sha" ;;
    smoke) X "python3 tests/protocol_smoke.py --permissions && sha256sum -c /root/ini.sha" ;;
    maint) X "python3 tests/native_maintenance_acceptance.py && sha256sum -c /root/ini.sha" ;;
    https) X "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq certbot pebble >/dev/null && chmod +x tests/native_https_acceptance.sh && URF_TEST_PUBLIC_RADIO=\${PUBLIC:-0} tests/native_https_acceptance.sh" ;;
    uninstall) X "printf 'UNINSTALL REVIEW VM\n' | ./uninstall.sh --apply && sha256sum -c /root/ini.sha && ! systemctl is-active --quiet urfd-ng && ! systemctl is-active --quiet urf-review-web && ! systemctl is-active --quiet urf-config-supervisor && echo UNINSTALL-OK" ;;
    *) echo "unknown stage $s"; exit 2 ;;
  esac
done
echo "=== DONE"
