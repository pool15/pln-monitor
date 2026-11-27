#!/usr/bin/env bash
#
# Regression test for av2-carriers.patch -- no hardware needed.
#
# Compiles the checkout's plc/ToneMaps2.c (with the patch applied) into a small
# harness whose network calls replay real QCA7500 tone-map replies (firmware
# 2.13.0.53 and 2.2.2.1218). The decoded maps must be
# bit-identical, with zero carrier shift, to the independent receive maps
# (int6ktone / VS_RX_TONE_MAP_CHAR) captured alongside them, over carriers
# 0-1153 -- the range that request reports correctly.
#
# Usage:  plctone-patch/test/run.sh /path/to/open-plc-utils
#
set -euo pipefail
OPU="$(cd "${1:?usage: $0 /path/to/open-plc-utils}" && pwd)"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT

grep -q "vs_tonemap_char_av2ext" "$OPU/plc/ToneMaps2.c" \
  || { echo "FAIL: $OPU/plc/ToneMaps2.c does not have the current av2-carriers.patch applied"; exit 1; }

gcc -O0 -I"$OPU/plc" -DSRC="\"$OPU/plc/ToneMaps2.c\"" "$HERE/replay.c" -o "$WORK/replay"

fail=0
for fw in 2.13.0.53 2.2.2.1218; do
  "$WORK/replay" "$HERE/frames-$fw.bin" > "$WORK/out-$fw.txt"
  python3 - "$WORK/out-$fw.txt" "$HERE/rxmap-$fw.txt" "$fw" <<'EOF' || fail=1
import re, sys
out, ref, fw = sys.argv[1:]
P = [[int(x) for x in m.group(2).split(',')[1:]]
     for ln in open(out) if (m := re.match(r'^(\d{4})((?:,\d{2}){6})', ln))]
R = [[int(x) for x in ln.split()[1:]]
     for ln in open(ref) if len(ln.split()) == 7 and ln.split()[0].isdigit()]
N = 1154
if len(P) != 2690:
    print(f"FAIL {fw}: decoded {len(P)} carriers, expected 2690"); sys.exit(1)
bad = sum(p != r for pr, rr in zip(P[:N], R[:N]) for p, r in zip(pr, rr))
if bad:
    print(f"FAIL {fw}: {bad} of {N*6} carrier-slot cells differ from the receive map"); sys.exit(1)
print(f"PASS {fw}: 2690 carriers decoded; carriers 0-{N-1} bit-identical to the receive map (0 of {N*6} cells differ)")
EOF
done
exit $fail
