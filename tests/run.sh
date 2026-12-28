#!/usr/bin/env bash
#
# pln-monitor's test suite. No hardware and no root needed: fake open-plc-utils
# tools (tests/fakebin) replay the sample captures in samples/.
#
# Usage:  tests/run.sh [--opu DIR]
#
#   --opu DIR   also run the plctone patch's replay test against the
#               open-plc-utils checkout in DIR (patch applied).
#
# Starts two collectors on loopback ports (A with PLC_UI_TOKEN set and a
# regulatory profile given in the environment, B with neither), runs smoke.py,
# hostile.py and roundtrip.py against them in that order, then counters.py (which
# runs its own collector) and slots.py, links.py and labels.py (which need none).
# Needs python3 (3.11+) with numpy and matplotlib, and bash.
# Exits non-zero if anything failed; the collectors' logs are printed then.
#
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OPU=
while [ $# -gt 0 ]; do
  case "$1" in
    --opu) OPU="${2:?--opu needs a directory}"; shift 2 ;;
    -h|--help) sed -n '3,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

PLN_TEST_DIR="$(mktemp -d)"
export PLN_TEST_DIR
export PLN_TEST_PORT_A="${PLN_TEST_PORT_A:-18081}" PLN_TEST_PORT_B="${PLN_TEST_PORT_B:-18082}"
export PLN_TEST_METRICS_A="${PLN_TEST_METRICS_A:-19081}" PLN_TEST_METRICS_B="${PLN_TEST_METRICS_B:-19082}"
pids=()
cleanup() {
  for p in "${pids[@]}"; do kill "$p" 2>/dev/null; done
  wait 2>/dev/null
  rm -rf "$PLN_TEST_DIR"
}
trap cleanup EXIT

failed=()
step() {   # step NAME COMMAND...
  local name=$1; shift
  echo; echo "=== $name"
  "$@" || failed+=("$name")
}

# --- offline: build /metrics from the sample captures ---------------------------
render() {
  out="$(python3 "$ROOT/collector/collector.py" --render-samples "$ROOT/samples")" || return 1
  for m in plc_member_count plc_station_info plc_active_carriers plc_rx_fec_ber_pct; do
    grep -q "^$m" <<<"$out" || { echo "FAIL render-samples: $m missing"; return 1; }
  done
  echo "PASS render-samples: exposition built from samples/"
}
step render-samples render
step grafana-com python3 "$ROOT/grafana/make-grafana-com.py" --check

# --- two collectors on fake tools ----------------------------------------------
start() {   # start NAME WEBPORT METRICSPORT [ENV=VALUE...]
  local name=$1 web=$2 met=$3; shift 3
  mkdir -p "$PLN_TEST_DIR/$name"
  env PATH="$ROOT/tests/fakebin:$PATH" PLC_IFACE=test0 PLC_DATA_DIR="$PLN_TEST_DIR/$name" \
      PLC_BIND=127.0.0.1 PLC_WEB_PORT="$web" PLC_METRICS_PORT="$met" \
      PLC_SPECTRAL_INTERVAL=0 PLC_XCHECK_INTERVAL=0 PLC_ANALYSIS_TIME= "$@" \
      python3 "$ROOT/collector/collector.py" > "$PLN_TEST_DIR/$name.log" 2>&1 &
  pids+=($!)
}
start A "$PLN_TEST_PORT_A" "$PLN_TEST_METRICS_A" PLC_UI_TOKEN=s3cret PLC_REG_PROFILE=uk-eu
start B "$PLN_TEST_PORT_B" "$PLN_TEST_METRICS_B"
ready() {
  for _ in $(seq 60); do
    python3 - "$PLN_TEST_PORT_A" "$PLN_TEST_PORT_B" 2>/dev/null <<'EOF' && return 0
import http.client, sys
for p in sys.argv[1:]:
    c = http.client.HTTPConnection("127.0.0.1", int(p), timeout=2)
    c.request("GET", "/api/auth"); c.getresponse().read()
EOF
    sleep 1
  done
  echo "FAIL: the collectors did not start"; return 1
}
step start ready

if [[ " ${failed[*]} " != *" start "* ]]; then
  step smoke python3 "$ROOT/tests/smoke.py"
  step hostile python3 "$ROOT/tests/hostile.py"
  step roundtrip python3 "$ROOT/tests/roundtrip.py"
fi
step counters python3 "$ROOT/tests/counters.py"
step slots python3 "$ROOT/tests/slots.py"
step links python3 "$ROOT/tests/links.py"
step labels python3 "$ROOT/tests/labels.py"

# --- the plctone patch ------------------------------------------------------------
if [ -n "$OPU" ]; then
  step plctone-replay bash "$ROOT/plctone-patch/test/run.sh" "$OPU"
fi

echo
if [ ${#failed[@]} -eq 0 ]; then
  echo "ALL PASSED"
  exit 0
fi
echo "FAILED: ${failed[*]}"
for n in A B; do
  echo; echo "--- collector $n log (last 40 lines)"
  tail -n 40 "$PLN_TEST_DIR/$n.log" 2>/dev/null
done
exit 1
