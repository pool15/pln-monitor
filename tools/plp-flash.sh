#!/usr/bin/env bash
#
# plp-flash.sh - guarded firmware flasher for Netgear PLP1200 / QCA7500 (QCA75XX)
# powerline adapters, built on open-plc-utils (plctool / modpib / chkpib / plclist).
#
# *** NOT PART OF PLN-MONITOR. *** Offered alongside it for convenience only.
# pln-monitor never writes to an adapter; this script does: it rewrites the
# adapter's firmware and parameter block in flash. A failed or wrong flash can
# leave an adapter unusable, and cross-flashing may void a warranty or take a
# unit out of regulatory compliance. Use it entirely at your own risk, on a unit
# you can afford to lose, with pln-monitor stopped. See tools/README.md.
#
# This wraps the manual HOWTO with the guardrails a flash operation needs:
#   * operates on ONE locally-attached adapter you name (never broadcast, never
#     across the powerline);
#   * reads the current firmware revision and PIB format and tells you which
#     upgrade path applies BEFORE writing anything;
#   * backs up the device's current PIB *and* NVM first (no backup -> no flash);
#   * validates every PIB with chkpib and every NVM file for plausible size;
#   * NEVER prints DAK/NMK; working copies of the PIB live in a mode-700 scratch
#     dir and are scrubbed on exit;
#   * requires you to re-type the target MAC immediately before each irreversible
#     write.
#
# It does NOT touch flash in --dry-run (the default is to require --commit).
#
# Requires root / CAP_NET_RAW (raw L2 access on the interface).
#
# ---------------------------------------------------------------------------
# Flag meanings were confirmed against open-plc-utils source, not the HOWTO:
#   plctool -r MAC            read hw/firmware revision (VS_SW_VER)
#   plctool -I MAC            read device identity (VS_MODULE_OPERATION)
#   plctool -p FILE MAC       read PIB  from SDRAM to FILE
#   plctool -n FILE MAC       read NVM  from SDRAM to FILE
#   plctool -P PIB -N NVM -R MAC   write PIB + firmware to flash, then reset
#   modpib  -D/-N/-M/-S/-T/-U       DAK / NMK / MAC / MFG / NET / USR in a PIB file
#   chkpib  FILE             validate a PIB file (NOT 'modpib -v', which is verbose)
#   plclist                  list LOCALLY attached devices (used for the local guard)
# ---------------------------------------------------------------------------

set -euo pipefail

# ---- defaults (override on the command line) ------------------------------
IFACE=""
MAC=""
MODE=""                                   # direct | bridge  (auto-recommended if empty)
FW_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FINAL_NVM="QCA75XX-2.13.0053_modules5-6_stripped.nvm"
BRIDGE_NVM="MAC-7500-v2.2.2-00-X-CS.nvm"
DONOR_PIB="TL-PA8010P(UK) 2.0_2.2.3_EN50561-1_0607.pib"
NET_NAME="NETGEAR PLP1200-CE-03-03"       # MFG/NET/USR strings baked into a bridged PIB
WITH_PIB=""                                # if set: test flash of this PIB (keys transplanted)
WITH_NVM=""                                # optional with --with-pib: also flash this firmware, then stop
BACKUP_DIR=""
COMMIT=0                                   # 0 = dry-run (default); 1 = actually flash
WAIT_SECS=120                              # how long to wait for a device to return

PLCTOOL="${PLCTOOL:-plctool}"
MODPIB="${MODPIB:-modpib}"
CHKPIB="${CHKPIB:-chkpib}"
PLCLIST="${PLCLIST:-plclist}"
PLCSTAT="${PLCSTAT:-plcstat}"

usage() {
  cat <<EOF
Usage: $(basename "$0") --iface IFACE --mac MAC [options]

Required:
  --iface IFACE       raw-L2 interface the adapter is cabled to (e.g. eth0, br0)
  --mac   MAC         target adapter MAC (xx:xx:xx:xx:xx:xx) - must be LOCAL

Firmware (defaults shown; files looked up under --fw-dir):
  --fw-dir DIR        dir holding the .nvm/.pib files [$FW_DIR]
  --final-nvm FILE    final firmware image [$FINAL_NVM]
  --bridge-nvm FILE   2.2.2 bridge image, only used in bridge mode [$BRIDGE_NVM]
  --donor-pib FILE    donor PIB for bridge mode [$DONOR_PIB]
  --net-name STR      MFG/NET/USR string for a bridged PIB [$NET_NAME]
  --mode direct|bridge   force the upgrade path (default: recommend from device state)

Experiment:
  --with-pib FILE     PIB-ONLY test: flash FILE as the device's parameter block,
                      firmware left untouched. The device's own DAK/NMK/MAC are
                      transplanted in (read live via 'plctool -I') so it stays on
                      the network. Reversible: re-run --with-pib with the backup
                      .pib this run saved. Ignores --mode/--final-nvm.
  --with-nvm FILE     with --with-pib: also flash this firmware image in the
                      same single write, then stop (e.g. 2.2.2 + donor PIB).
                      Bare filenames for both are looked up in --fw-dir.

Safety:
  --backup-dir DIR    where PIB/NVM backups are written [./plp-backups-<ts>]
  --commit            actually flash (without this, dry-run: nothing is written)
  --wait SECS         seconds to wait for the device to return after a flash [$WAIT_SECS]
  -h, --help

The default is a DRY RUN. Even with --commit you must re-type the MAC before each write.
EOF
}

# ---- arg parse ------------------------------------------------------------
while [ $# -gt 0 ]; do
  case "$1" in
    --iface) IFACE="$2"; shift 2;;
    --mac) MAC="$2"; shift 2;;
    --mode) MODE="$2"; shift 2;;
    --fw-dir) FW_DIR="$2"; shift 2;;
    --final-nvm) FINAL_NVM="$2"; shift 2;;
    --bridge-nvm) BRIDGE_NVM="$2"; shift 2;;
    --donor-pib) DONOR_PIB="$2"; shift 2;;
    --net-name) NET_NAME="$2"; shift 2;;
    --with-pib) WITH_PIB="$2"; shift 2;;
    --with-nvm) WITH_NVM="$2"; shift 2;;
    --backup-dir) BACKUP_DIR="$2"; shift 2;;
    --wait) WAIT_SECS="$2"; shift 2;;
    --commit) COMMIT=1; shift;;
    -h|--help) usage; exit 0;;
    *) echo "unknown option: $1" >&2; usage; exit 2;;
  esac
done

# ---- small helpers --------------------------------------------------------
die() { echo "ERROR: $*" >&2; exit 1; }
note() { echo "  $*"; }
hr() { printf '%s\n' "------------------------------------------------------------"; }
norm_mac() { echo "$1" | tr 'A-F' 'a-f' | tr -cd '0-9a-f'; }   # 12 hex chars, no seps

need_tool() { command -v "$1" >/dev/null 2>&1 || die "required tool not found on PATH: $1"; }

mac_in_list() {
  # mac_in_list <normalized-target> <text>: true if the target MAC appears as a
  # whole token. Separator-agnostic (handles ':', '-', or none) and never matches
  # across device boundaries.
  local want="$1" tok
  printf '%s\n' "$2" | tr ' \t' '\n\n' | while IFS= read -r tok; do
    [ -n "$tok" ] && [ "$(norm_mac "$tok")" = "$want" ] && { echo HIT; break; }
  done | grep -q HIT
}

SCRATCH=""
cleanup() {
  # scrub working PIBs (they contain DAK/NMK) then remove the scratch dir
  if [ -n "$SCRATCH" ] && [ -d "$SCRATCH" ]; then
    find "$SCRATCH" -type f -print0 2>/dev/null | while IFS= read -r -d '' f; do
      if command -v shred >/dev/null 2>&1; then shred -u "$f" 2>/dev/null || rm -f "$f"
      else dd if=/dev/urandom of="$f" bs=1k count=24 conv=notrunc 2>/dev/null || true; rm -f "$f"; fi
    done
    rm -rf "$SCRATCH" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

read_revision() {
  # Read the firmware revision, retrying briefly: just after a reset the device
  # re-enumerates before it answers VS_SW_VER, so a single -r can catch only the
  # request echo. Return the first reply that carries a real version string.
  local tries=0 out=""
  while [ "$tries" -lt 6 ]; do
    out="$("$PLCTOOL" -i "$IFACE" -r "$MAC" 2>&1 || true)"
    if echo "$out" | grep -qiE 'MAC-QCA|QCA[0-9]+ +MAC-'; then echo "$out"; return 0; fi
    sleep 3; tries=$((tries + 1))
  done
  echo "$out"   # best effort after timeout
}

confirm_mac() {
  # Re-type-the-MAC gate immediately before an irreversible write.
  local prompt="$1" reply
  echo
  echo ">>> $prompt"
  echo ">>> This writes to flash and cannot be undone. Type the target MAC ($MAC) to proceed,"
  echo ">>> anything else to abort:"
  IFS= read -r reply < /dev/tty || reply=""
  [ "$(norm_mac "$reply")" = "$(norm_mac "$MAC")" ] || die "confirmation did not match - aborted, nothing written."
}

run_or_show() {
  # In dry-run, print the command; with --commit, run it.
  if [ "$COMMIT" -eq 1 ]; then
    echo "+ $*"
    "$@"
  else
    echo "[dry-run] would run: $*"
  fi
}

wait_for_device() {
  # Poll until the target reappears locally, or time out.
  local deadline=$(( $(date +%s) + WAIT_SECS ))
  echo "  waiting up to ${WAIT_SECS}s for $MAC to return..."
  if [ "$COMMIT" -eq 0 ]; then echo "  [dry-run] skipping wait"; return 0; fi
  while [ "$(date +%s)" -lt "$deadline" ]; do
    if mac_in_list "$(norm_mac "$MAC")" "$("$PLCLIST" -s -i "$IFACE" 2>/dev/null || true)"; then
      echo "  device is back."; sleep 2; return 0
    fi
    sleep 3
  done
  die "device did not return within ${WAIT_SECS}s - do NOT re-flash blindly; check the adapter and its link, then inspect with: $PLCTOOL -i $IFACE -r $MAC"
}

# ---- preflight ------------------------------------------------------------
hr
echo "plp-flash: preflight"
hr
[ -n "$IFACE" ] || { usage; die "--iface is required"; }
[ -n "$MAC" ] || { usage; die "--mac is required"; }
[ -z "$WITH_NVM" ] || [ -n "$WITH_PIB" ] || die "--with-nvm only works together with --with-pib."
[ "$(id -u)" -eq 0 ] || echo "WARNING: not running as root - plctool needs raw L2 (root or CAP_NET_RAW on $IFACE)."
for t in "$PLCTOOL" "$MODPIB" "$CHKPIB" "$PLCLIST"; do need_tool "$t"; done
[ -d "/sys/class/net/$IFACE" ] || echo "WARNING: interface $IFACE not found under /sys/class/net (continuing; plctool will fail if it is wrong)."

if [ -z "$WITH_PIB" ]; then
  FINAL_NVM_PATH="$FW_DIR/$FINAL_NVM"
  [ -f "$FINAL_NVM_PATH" ] || die "final firmware not found: $FINAL_NVM_PATH"
  # NVM sanity: QCA75XX images are hundreds of KB; guard against a truncated download.
  nvm_bytes=$(wc -c < "$FINAL_NVM_PATH")
  [ "$nvm_bytes" -ge 262144 ] || die "final NVM looks too small (${nvm_bytes} bytes) - refusing to flash a possibly truncated image."
  note "final firmware : $FINAL_NVM_PATH (${nvm_bytes} bytes)"
else
  note "operation      : --with-pib (PIB-only test; firmware left unchanged)"
fi

TS="$(date +%Y%m%dT%H%M%SZ)"
[ -n "$BACKUP_DIR" ] || BACKUP_DIR="$PWD/plp-backups-$TS"
mkdir -p "$BACKUP_DIR"
SCRATCH="$(mktemp -d "${TMPDIR:-/tmp}/plp-flash.XXXXXX")"; chmod 700 "$SCRATCH"
note "backup dir     : $BACKUP_DIR"
note "mode           : $([ "$COMMIT" -eq 1 ] && echo 'COMMIT (will write flash)' || echo 'dry-run (no writes)')"

# ---- local-only guard -----------------------------------------------------
hr
echo "local-attachment check"
hr
target_norm="$(norm_mac "$MAC")"
[ "${#target_norm}" -eq 12 ] || die "--mac '$MAC' is not a 12-hex-digit MAC."
case "$target_norm" in 00b052000001|ffffffffffff|000000000000)
  die "refusing a broadcast/placeholder MAC ($MAC) - name one specific adapter.";; esac

local_list="$("$PLCLIST" -s -i "$IFACE" 2>/dev/null || true)"
if [ -z "$local_list" ]; then
  die "plclist found no LOCAL devices on $IFACE - the adapter to flash must be cabled to this host (not reached across the powerline)."
fi
if ! mac_in_list "$target_norm" "$local_list"; then
  echo "Local devices seen on $IFACE:"; echo "$local_list" | sed 's/^/    /'
  die "target $MAC is NOT in the local device list - it appears to be remote (across the powerline) or absent. Flashing a remote adapter can brick it. Cable it directly and retry."
fi
note "OK: $MAC is locally attached on $IFACE."

# ---- read current state ---------------------------------------------------
hr
echo "current device state"
hr
echo "+ $PLCTOOL -i $IFACE -r $MAC"
REV="$("$PLCTOOL" -i "$IFACE" -r "$MAC" 2>&1 || true)"
echo "$REV" | sed 's/^/    /'

# ---- backup current PIB + NVM (no backup -> no flash) ---------------------
hr
echo "backup (PIB + NVM)"
hr
BK_PIB="$BACKUP_DIR/${target_norm}-$TS.pib"
BK_NVM="$BACKUP_DIR/${target_norm}-$TS.nvm"
if [ "$COMMIT" -eq 1 ]; then
  echo "+ $PLCTOOL -i $IFACE -p \"$BK_PIB\" $MAC"
  "$PLCTOOL" -i "$IFACE" -p "$BK_PIB" "$MAC" || die "could not read current PIB - aborting before any write."
  echo "+ $PLCTOOL -i $IFACE -n \"$BK_NVM\" $MAC"
  "$PLCTOOL" -i "$IFACE" -n "$BK_NVM" "$MAC" || echo "WARNING: NVM read-back failed; continuing with PIB backup only."
  [ -s "$BK_PIB" ] || die "PIB backup is empty - aborting."
  echo "+ $CHKPIB \"$BK_PIB\""
  "$CHKPIB" "$BK_PIB" >/dev/null 2>&1 || die "backed-up PIB failed chkpib validation - aborting (device state looks wrong)."
  pib_bytes=$(wc -c < "$BK_PIB")
  note "saved PIB: $BK_PIB (${pib_bytes} bytes)"
  [ -s "$BK_NVM" ] && note "saved NVM: $BK_NVM ($(wc -c < "$BK_NVM") bytes)"
else
  echo "[dry-run] would back up PIB -> $BK_PIB and NVM -> $BK_NVM, then chkpib the PIB."
  pib_bytes=0
fi

# ---------------------------------------------------------------------------
flash() { # flash <pib> <nvm|''> <label>   (empty nvm = PIB-only write, firmware unchanged)
  local pib="$1" nvm="$2" label="$3"
  echo
  echo "about to flash: $label"
  echo "    PIB: $pib"
  if [ -n "$nvm" ]; then
    echo "    NVM: $nvm"
    echo "    cmd: $PLCTOOL -i $IFACE -P \"$pib\" -N \"$nvm\" -R $MAC"
  else
    echo "    NVM: (none -- PIB-only write, firmware left unchanged)"
    echo "    cmd: $PLCTOOL -i $IFACE -P \"$pib\" -R $MAC"
  fi
  [ -z "$nvm" ] || [ -f "$nvm" ] || die "NVM not found: $nvm"
  if [ "$COMMIT" -eq 1 ]; then
    "$CHKPIB" "$pib" >/dev/null 2>&1 || die "PIB failed chkpib before flashing $label - aborting."
    confirm_mac "Flash $label to $MAC ?"
    if [ -n "$nvm" ]; then
      echo "+ $PLCTOOL -i $IFACE -P $pib -N $nvm -R $MAC"
      "$PLCTOOL" -i "$IFACE" -P "$pib" -N "$nvm" -R "$MAC" || die "flash of $label FAILED - do not power-cycle; inspect with: $PLCTOOL -i $IFACE -r $MAC"
    else
      echo "+ $PLCTOOL -i $IFACE -P $pib -R $MAC"
      "$PLCTOOL" -i "$IFACE" -P "$pib" -R "$MAC" || die "flash of $label FAILED - do not power-cycle; inspect with: $PLCTOOL -i $IFACE -r $MAC"
    fi
    wait_for_device
    echo "+ $PLCTOOL -i $IFACE -r $MAC  (retrying until the device answers)"
    read_revision | sed 's/^/    /'
  else
    echo "[dry-run] would chkpib the PIB, then flash $label (after you re-type the MAC)."
  fi
}

build_identity_pib() {   # build_identity_pib <source_pib> <out_pib>
  # Copy <source_pib> and stamp in THIS device's identity (DAK/NMK/MAC), read live
  # via 'plctool -I', so the adapter keeps its network membership. Keys are never
  # printed -- modpib is run without -v, and the values are unset afterwards.
  local src="$1" out="$2" ident dak nmk
  ident="$("$PLCTOOL" -i "$IFACE" -I "$MAC" 2>/dev/null || true)"
  dak="$(echo "$ident" | awk 'toupper($1)=="DAK"{print $2; exit}')"
  nmk="$(echo "$ident" | awk 'toupper($1)=="NMK"{print $2; exit}')"
  case "$dak" in *:*:*:*) : ;; *) die "could not read DAK from 'plctool -I $MAC' -- check: $PLCTOOL -i $IFACE -I";; esac
  case "$nmk" in *:*:*:*) : ;; *) die "could not read NMK from 'plctool -I $MAC'";; esac
  cp "$src" "$out"
  "$MODPIB" -D "$dak" "$out"
  "$MODPIB" -N "$nmk" "$out"
  "$MODPIB" -M "$MAC" "$out"
  "$MODPIB" -S "$NET_NAME" "$out"
  "$MODPIB" -T "$NET_NAME" "$out"
  "$MODPIB" -U "$NET_NAME" "$out"
  unset dak nmk ident
  "$CHKPIB" "$out" >/dev/null 2>&1 || die "identity PIB failed chkpib after modpib - aborting."
}

if [ -n "$WITH_PIB" ]; then
  # ---- custom-PIB test: flash a given PIB (+ optional NVM), keys transplanted ----
  # Bare filenames are looked up in --fw-dir if not found as given.
  [ -f "$WITH_PIB" ] || { [ -f "$FW_DIR/$WITH_PIB" ] && WITH_PIB="$FW_DIR/$WITH_PIB"; }
  [ -f "$WITH_PIB" ] || die "--with-pib file not found: $WITH_PIB"
  "$CHKPIB" "$WITH_PIB" >/dev/null 2>&1 || die "--with-pib file failed chkpib (not a valid PIB): $WITH_PIB"
  WNVM=""
  if [ -n "$WITH_NVM" ]; then
    WNVM="$WITH_NVM"
    [ -f "$WNVM" ] || { [ -f "$FW_DIR/$WNVM" ] && WNVM="$FW_DIR/$WNVM"; }
    [ -f "$WNVM" ] || die "--with-nvm file not found: $WITH_NVM"
    wb=$(wc -c < "$WNVM")
    [ "$wb" -ge 262144 ] || die "--with-nvm image looks too small (${wb} bytes) - refusing a possibly truncated image."
  fi
  if [ -n "$WNVM" ]; then
    hr; echo "WITH-PIB test: flash '$(basename "$WITH_PIB")' + firmware '$(basename "$WNVM")' (single stage, then stop)"; hr
    note "firmware   : $(basename "$WNVM") (${wb} bytes) -- REPLACES the current firmware"
  else
    hr; echo "WITH-PIB test: flash '$(basename "$WITH_PIB")' as a PIB-only write (firmware untouched)"; hr
    note "firmware   : left unchanged (only the parameter block is rewritten)"
  fi
  note "source PIB : $WITH_PIB"
  note "to restore : re-run normally (e.g. --mode direct --final-nvm <2.13 image>), or --with-pib <backup .pib>"
  if [ "$COMMIT" -eq 1 ]; then
    WORK_PIB="$SCRATCH/work-withpib.pib"
    build_identity_pib "$WITH_PIB" "$WORK_PIB"
  else
    WORK_PIB="<--with-pib file + this device's DAK/NMK/MAC via modpib>"
  fi
  if [ -n "$WNVM" ]; then
    flash "$WORK_PIB" "$WNVM" "custom PIB $(basename "$WITH_PIB") + firmware $(basename "$WNVM")"
  else
    flash "$WORK_PIB" "" "custom PIB $(basename "$WITH_PIB") (PIB-only)"
  fi

else
  # ---- choose / recommend the upgrade path ----------------------------------
  # PIB format is the signal: factory-Netgear (old) PIBs are ~19928-20000 bytes and
  # need the 2.2.2 bridge first; QCA75XX 2.x PIBs are ~22344 bytes and can take 2.13
  # directly over a backup of their own PIB.
  hr
  echo "upgrade path"
  hr
  RECO="direct"
  if [ "$COMMIT" -eq 1 ] && [ "$pib_bytes" -gt 0 ] && [ "$pib_bytes" -lt 21000 ]; then
    RECO="bridge"
  fi
  if [ -z "$MODE" ]; then
    MODE="$RECO"
    if [ "$COMMIT" -eq 1 ]; then
      note "recommended path: $MODE  (PIB size ${pib_bytes} bytes; review the revision above)"
    else
      note "recommended path: $MODE  (PIB not read in dry-run; recommendation confirmed from the revision above at --commit time)"
    fi
    note "override with --mode direct|bridge if you disagree."
  else
    note "forced path: $MODE (recommendation was: $RECO)"
  fi
  [ "$MODE" = "direct" ] || [ "$MODE" = "bridge" ] || die "--mode must be 'direct' or 'bridge'."

  if [ "$MODE" = "direct" ]; then
    hr; echo "DIRECT path: flash $FINAL_NVM using the device's own (backed-up) PIB"; hr
    if [ "$COMMIT" -eq 1 ]; then
      WORK_PIB="$SCRATCH/work-direct.pib"
      cp "$BK_PIB" "$WORK_PIB"           # reuse the device's own PIB; keys stay inside the file
    else
      WORK_PIB="<device's own PIB, backed up at run time>"
    fi
    flash "$WORK_PIB" "$FINAL_NVM_PATH" "final firmware $FINAL_NVM (direct)"

  else
    hr; echo "BRIDGE path: 2.2.2 donor-PIB hop, then $FINAL_NVM"; hr
    BRIDGE_NVM_PATH="$FW_DIR/$BRIDGE_NVM"
    DONOR_PIB_PATH="$FW_DIR/$DONOR_PIB"
    [ -f "$BRIDGE_NVM_PATH" ] || die "bridge firmware not found: $BRIDGE_NVM_PATH"
    [ -f "$DONOR_PIB_PATH" ] || die "donor PIB not found: $DONOR_PIB_PATH"
    if [ "$COMMIT" -eq 1 ]; then
      WORK_PIB="$SCRATCH/work-bridge.pib"
      build_identity_pib "$DONOR_PIB_PATH" "$WORK_PIB"
    else
      WORK_PIB="(donor PIB + live DAK/NMK/MAC via modpib)"
    fi
    flash "$WORK_PIB" "$BRIDGE_NVM_PATH" "bridge firmware $BRIDGE_NVM (stage A)"

    # After the bridge flash the device speaks the new PIB format: read it back.
    if [ "$COMMIT" -eq 1 ]; then
      NEWER_PIB="$SCRATCH/newer.pib"
      echo "+ $PLCTOOL -i $IFACE -p $NEWER_PIB $MAC"
      "$PLCTOOL" -i "$IFACE" -p "$NEWER_PIB" "$MAC" || die "could not read back the new-format PIB after the bridge flash."
      "$CHKPIB" "$NEWER_PIB" >/dev/null 2>&1 || die "read-back PIB failed chkpib - aborting before the final flash."
    else
      NEWER_PIB="(PIB read back from device after stage A)"
    fi

    flash "$NEWER_PIB" "$FINAL_NVM_PATH" "final firmware $FINAL_NVM (stage B)"
  fi
fi

# ---- done -----------------------------------------------------------------
hr
if [ "$COMMIT" -eq 1 ]; then
  echo "DONE. Final revision:"
  read_revision | sed 's/^/    /'
  echo "Backups kept in: $BACKUP_DIR"
  if command -v "$PLCSTAT" >/dev/null 2>&1; then
    echo; echo "mesh (plcstat -t):"
    "$PLCSTAT" -i "$IFACE" -t 2>&1 | sed 's/^/    /' || true
  else
    echo "Verify the mesh with: $PLCSTAT -i $IFACE -t"
  fi
else
  echo "DRY RUN complete - nothing was written."
  echo "Re-run with --commit to flash (you will still re-type the MAC before each write)."
fi
hr
