#!/usr/bin/env python3
"""Parse patched (AV2-capable) plctone output into a structured capture.

Handles both `plctone` (tone map, with a trailing map column) and
`plctone -s` (signal-to-noise, with per-slot summary blocks). Emits the
full capture as JSON and the per-carrier spectrum as CSV.

Per carrier we record bit-loading (modulation order) per slot; SNR / ATN /
BPC come only as per-slot link-level aggregates, so they are kept in the
summary section, not per carrier.

Carrier -> frequency uses open-plc-utils' INDEX_TO_FREQ (pib.h):
freq(MHz) = (carrier + 74) / 40.96.
"""
from __future__ import annotations

import argparse
import csv
import datetime as _dt
import json
import re
import sys
from statistics import mean

# open-plc-utils pib.h INDEX_TO_FREQ: freq(MHz) = (carrier + 74) / 40.96
CARRIER_FREQ_OFFSET = 74
CARRIERS_PER_MHZ = 40.96

# One carrier line from the patched plctone (plctone-patch/): a 4-digit carrier
# index and the bits per carrier in each of the 6 tone-map slots, then the
# optional map value. The layout is set by our pinned plctone build, not by
# adapter firmware; 6 slots is the AV2 tone-map structure (the s0..s5 columns
# of the capture CSVs and bundle.CSV_HEADER assume it too). A line that doesn't
# match is skipped, and a reply with no matching lines fails the capture with
# "no carriers in plctone's reply".
_CARRIER_RE = re.compile(
    r"^(?P<index>\d{4})"
    r"(?P<slots>(?:,\d{2}){6})"
    r"(?:\s+(?P<mapval>\d{3}))?\s*$"
)
_SUMMARY_RE = re.compile(r"^\s*(?P<label>SNR|ATN|BPC|AGC|GIL)\s*,(?P<rest>.+?)\s*$")
_WARN_RE = re.compile(r"^plctone:\s")


def _num(tok: str):
    """Parse one summary token: float, or None for 'inf'/non-numeric."""
    tok = tok.strip()
    if tok.lower() in ("inf", "-inf", "+inf", "nan"):
        return None
    try:
        return float(tok)
    except ValueError:
        try:
            return int(tok)
        except ValueError:
            return None


def parse(text: str) -> dict:
    carriers: list[dict] = []
    summaries: list[dict] = []
    warnings = 0
    cur: dict | None = None  # summary block being accumulated

    def flush():
        nonlocal cur
        if cur:
            summaries.append(cur)
            cur = None

    for line in text.splitlines():
        if _WARN_RE.match(line):
            warnings += 1
            continue
        m = _CARRIER_RE.match(line)
        if m:
            flush()
            slots = [int(v) for v in m.group("slots").lstrip(",").split(",")]
            row = {
                "carrier": int(m.group("index")),
                "slots": slots,
                "bits_mean": round(mean(slots), 4),
            }
            if m.group("mapval") is not None:
                row["mapval"] = int(m.group("mapval"))
            carriers.append(row)
            continue
        s = _SUMMARY_RE.match(line)
        if s:
            if cur is None:
                cur = {}
            label = s.group("label")
            toks = re.split(r"[,\s]+", s.group("rest").strip())
            cur[label] = [_num(t) for t in toks if t != ""]
            continue
        # blank / unrecognised line ends any open summary block
        if not line.strip():
            flush()

    flush()

    active = [c for c in carriers if any(c["slots"])]
    mode = "snr" if summaries else "tonemap"
    for c in carriers:
        c["freq_mhz"] = round((c["carrier"] + CARRIER_FREQ_OFFSET) / CARRIERS_PER_MHZ, 5)

    return {
        "meta": {
            "mode": mode,
            "total_carriers": len(carriers),
            "active_carriers": len(active),
            "warnings": warnings,
            "carriers_per_mhz": CARRIERS_PER_MHZ,
            "freq_offset": CARRIER_FREQ_OFFSET,
        },
        "carriers": carriers,
        "summaries": summaries,
    }


def _meta_from_name(name: str) -> dict:
    # e.g. snr-A001-A002.txt -> device A001, peer A002
    m = re.search(r"-([0-9A-Fa-f]{4})-([0-9A-Fa-f]{4})", name)
    if m:
        return {"device": m.group(1).upper(), "peer": m.group(2).upper()}
    return {}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Parse plctone output into CSV/JSON.")
    ap.add_argument("input", help="plctone capture file ('-' for stdin)")
    ap.add_argument("--csv", help="write per-carrier spectrum CSV here")
    ap.add_argument("--json", help="write full capture JSON here")
    ap.add_argument("--device", help="local adapter MAC (overrides filename)")
    ap.add_argument("--peer", help="peer adapter MAC (overrides filename)")
    ap.add_argument("--direction", help="e.g. 'local->peer'")
    ap.add_argument("--timestamp", help="ISO timestamp (default: now, UTC)")
    args = ap.parse_args(argv)

    if args.input == "-":
        text = sys.stdin.read()
    else:
        with open(args.input, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    cap = parse(text)

    meta = cap["meta"]
    meta.update(_meta_from_name(args.input if args.input != "-" else ""))
    if args.device:
        meta["device"] = args.device
    if args.peer:
        meta["peer"] = args.peer
    if args.direction:
        meta["direction"] = args.direction
    meta["captured_at"] = args.timestamp or _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(cap, fh, indent=2)
    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["carrier", "freq_mhz", "s0", "s1", "s2", "s3", "s4", "s5", "bits_mean"])
            for c in cap["carriers"]:
                w.writerow([c["carrier"], c["freq_mhz"], *c["slots"], c["bits_mean"]])

    if not (args.json or args.csv):
        json.dump(cap["meta"], sys.stdout, indent=2)
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
