#!/usr/bin/env bash
#
# Smoke-test a built pln-monitor image. No adapter needed.
#
# Usage:  tests/container.sh IMAGE
#
# 1. Runs the image's real plcstat as the image's own (non-root) user with only
#    CAP_NET_RAW, as deploy/docker-compose.yml does, on the loopback interface:
#    it must be able to open its raw socket (no adapter answers, which is fine).
# 2. Starts the image the same way (read-only root filesystem, /tmp in memory,
#    a fresh data volume) with tests/fakebin standing in for the tools, and runs
#    tests/smoke.py against it.
#
# Needs docker, python3 and free ports 18092 and 19092 on the host.
#
set -uo pipefail
IMAGE="${1:?usage: $0 IMAGE}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAME="pln-smoke-$$"
VOL="pln-smoke-$$"
WEB=18092 MET=19092
RUN=(--network host --cap-drop ALL --cap-add NET_RAW --read-only --tmpfs /tmp)
cleanup() {
  docker rm -f "$NAME" >/dev/null 2>&1
  docker volume rm "$VOL" >/dev/null 2>&1
}
trap cleanup EXIT
fail=0

echo "=== raw socket as the image user, CAP_NET_RAW only"
out="$(docker run --rm "${RUN[@]}" --entrypoint sh "$IMAGE" -c \
       'id -u; plcstat -i lo -t; echo "rc=$?"' 2>&1)"
echo "$out"
if grep -q "^0$" <<<"$out"; then echo "FAIL: the image runs as root"; fail=1; fi
if grep -qi "not permitted" <<<"$out" || ! grep -q "rc=0" <<<"$out"; then
  echo "FAIL: plcstat could not open its raw socket"; fail=1
else
  echo "PASS: plcstat opened its raw socket without root"
fi

echo; echo "=== no setuid/setgid files in the image"
suid="$(docker run --rm --entrypoint sh "$IMAGE" -c 'find / -xdev -type f -perm /6000 2>/dev/null')"
if [ -n "$suid" ]; then echo "FAIL: setuid/setgid files:"; echo "$suid"; fail=1; else echo "PASS: none"; fi

echo; echo "=== collector on fake tools, then tests/smoke.py"
docker run -d --name "$NAME" "${RUN[@]}" -v "$VOL:/data" \
  -v "$ROOT/tests:/opt/pln-monitor/tests:ro" \
  -e PLC_IFACE=test0 -e PLC_WEB_PORT=$WEB -e PLC_METRICS_PORT=$MET -e PLC_BIND=127.0.0.1 \
  -e PLC_PLCSTAT=/opt/pln-monitor/tests/fakebin/plcstat \
  -e PLC_PLCTONE=/opt/pln-monitor/tests/fakebin/plctone \
  -e PLC_INT6KTONE=/opt/pln-monitor/tests/fakebin/int6ktone \
  -e PLN_TEST_DIR=/tmp -e PLC_SPECTRAL_INTERVAL=0 -e PLC_XCHECK_INTERVAL=0 -e PLC_ANALYSIS_TIME= \
  "$IMAGE" >/dev/null || { echo "FAIL: container did not start"; exit 1; }
PLN_TEST_PORT_B=$WEB PLN_TEST_METRICS_B=$MET python3 "$ROOT/tests/smoke.py" || fail=1
if ! curl -s "http://127.0.0.1:$MET/metrics" | grep -q 'plc_collector_info{.*container="yes"'; then
  echo "FAIL: collector doesn't know it's in a container"; fail=1
fi
if [ $fail -ne 0 ]; then
  echo; echo "--- container log"; docker logs "$NAME" 2>&1 | tail -40
  echo; echo "FAILED"; exit 1
fi
echo; echo "ALL PASSED"
