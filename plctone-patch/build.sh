#!/usr/bin/env bash
#
# Build the open-plc-utils tools pln-monitor needs (plcstat, plctone, int6ktone)
# from the pinned upstream commit with av2-carriers.patch applied, checked by
# the replay test before anything is built.
#
# Usage:  plctone-patch/build.sh [--src DIR] [--install BINDIR]
#
#   --src DIR         use (or create) the open-plc-utils checkout in DIR
#                     (default: ./open-plc-utils). An existing checkout must be
#                     at the pinned commit; uncommitted changes other than the
#                     patch are refused.
#   --install BINDIR  copy the three tools to BINDIR, mode 0755 (not setuid).
#                     They need root or CAP_NET_RAW to run.
#
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=/dev/null
. "$HERE/UPSTREAM"
SRC=./open-plc-utils
BINDIR=
while [ $# -gt 0 ]; do
  case "$1" in
    --src) SRC="${2:?--src needs a directory}"; shift 2 ;;
    --install) BINDIR="${2:?--install needs a directory}"; shift 2 ;;
    -h|--help) sed -n '3,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

if [ ! -d "$SRC/.git" ]; then
  echo "== cloning $OPU_REPO into $SRC"
  git clone --quiet "$OPU_REPO" "$SRC"
  git -C "$SRC" -c advice.detachedHead=false checkout --quiet "$OPU_COMMIT"
fi
head="$(git -C "$SRC" rev-parse HEAD)"
if [ "$head" != "$OPU_COMMIT" ]; then
  echo "FAIL: $SRC is at $head, not the pinned $OPU_COMMIT" >&2
  echo "      (git -C $SRC checkout $OPU_COMMIT, after stashing any changes)" >&2
  exit 1
fi

changed="$(git -C "$SRC" status --porcelain --untracked-files=no)"
if [ -z "$changed" ]; then
  echo "== applying av2-carriers.patch"
  git -C "$SRC" apply "$HERE/av2-carriers.patch"
elif git -C "$SRC" apply --reverse --check "$HERE/av2-carriers.patch" 2>/dev/null \
     && [ "$(echo "$changed" | awk '{print $2}' | sort | tr '\n' ' ')" = "plc/ToneMaps2.c plc/plc.h " ]; then
  echo "== av2-carriers.patch already applied"
else
  echo "FAIL: $SRC has changes other than av2-carriers.patch:" >&2
  echo "$changed" >&2
  exit 1
fi

echo "== replay test"
bash "$HERE/test/run.sh" "$SRC"

echo "== building plcstat, plctone, int6ktone"
make -C "$SRC/plc" --no-print-directory -j"$(nproc 2>/dev/null || echo 2)" plcstat plctone int6ktone >/dev/null

if [ -n "$BINDIR" ]; then
  install -d "$BINDIR"
  install -m 0755 "$SRC/plc/plcstat" "$SRC/plc/plctone" "$SRC/plc/int6ktone" "$BINDIR/"
  echo "== installed to $BINDIR (run them as root, or give them CAP_NET_RAW)"
else
  echo "== built in $SRC/plc"
fi
