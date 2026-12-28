#!/usr/bin/env python3
"""Parse plcstat link-statistics output into structured data: `-d {tx,rx} -s CSMA-ALL` (all
links) and `-d both -s CSMA-PEER -p MAC` (one link).

Field order follows LinkStatistics.c (open-plc-utils):
  TX line : PBs pass, PBs fail, PB err%, MPDU ackd, MPDU fail, MPDU coll, MPDU err%
  RX line : PBs pass, PBs fail, PB err%, MPDU ackd, MPDU fail, MPDU err%   (no coll)
  PHY rows: interval, RX PHY rate Mbps, PBs pass, PBs fail, PB err%, BER pass, BER fail, BER err%
  ALL row : PBs pass, PBs fail, PB err%, BER pass, BER fail, BER err%, FEC BER%

These are cumulative counters, so the useful monitoring signal is their rate of
change over time (Prometheus rate()); the percentages are point-in-time and can be
recomputed from the counters.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import re
import sys


def _pct(tok: str):
    return float(tok.rstrip("%")) if tok not in ("", None) else None


def parse(text: str) -> dict:
    out: dict = {"tx": None, "rx": None, "rx_intervals": [], "rx_all": None, "errors": []}
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if "refused request" in s or "Invalid argument" in s or "Bad " in s:
            out["errors"].append(s)
            continue
        t = s.split()
        head = t[0]
        if head == "TX" and len(t) >= 8:
            out["tx"] = {
                "pbs_pass": int(t[1]), "pbs_fail": int(t[2]), "pb_err_pct": _pct(t[3]),
                "mpdu_ackd": int(t[4]), "mpdu_fail": int(t[5]), "mpdu_coll": int(t[6]),
                "mpdu_err_pct": _pct(t[7]),
            }
        elif head == "RX" and len(t) >= 7:
            out["rx"] = {
                "pbs_pass": int(t[1]), "pbs_fail": int(t[2]), "pb_err_pct": _pct(t[3]),
                "mpdu_ackd": int(t[4]), "mpdu_fail": int(t[5]), "mpdu_err_pct": _pct(t[6]),
            }
        elif head == "ALL" and len(t) >= 8:
            out["rx_all"] = {
                "pbs_pass": int(t[1]), "pbs_fail": int(t[2]), "pb_err_pct": _pct(t[3]),
                "ber_pass": int(t[4]), "ber_fail": int(t[5]), "ber_err_pct": _pct(t[6]),
                "fec_ber_pct": _pct(t[7]),
            }
        elif re.fullmatch(r"\d+", head) and len(t) >= 8:
            out["rx_intervals"].append({
                "interval": int(t[0]), "phy_rate_mbps": int(t[1]),
                "pbs_pass": int(t[2]), "pbs_fail": int(t[3]), "pb_err_pct": _pct(t[4]),
                "ber_pass": int(t[5]), "ber_fail": int(t[6]), "ber_err_pct": _pct(t[7]),
            })
        # header rows (DIR/PHY/dashes) fall through and are ignored
    return out


def to_metrics(cap: dict) -> dict:
    """Flatten to Prometheus-friendly name -> value (counters + a couple of gauges)."""
    m: dict = {}
    for d in ("tx", "rx"):
        blk = cap.get(d)
        if blk:
            for k in ("pbs_pass", "pbs_fail", "mpdu_ackd", "mpdu_fail"):
                if k in blk:
                    m[f"plc_{d}_{k}_total"] = blk[k]
            if "mpdu_coll" in blk:
                m[f"plc_{d}_mpdu_coll_total"] = blk["mpdu_coll"]
    if cap.get("rx_all"):
        a = cap["rx_all"]
        m["plc_rx_ber_pass_total"] = a["ber_pass"]
        m["plc_rx_ber_fail_total"] = a["ber_fail"]
        m["plc_rx_fec_ber_pct"] = a["fec_ber_pct"]      # gauge
    # The per-interval RX PHY rates (rx_intervals) are parsed but not exported (the Status page
    # shows them on hover): the
    # VS_LNK_STATS reply carries each in one byte, so on AV2 links they saturate at
    # 255 Mbit/s and a max/min spread is misleading (docs/roadmap.md).
    return m


def _meta_from_name(name: str) -> dict:
    mm = re.search(r"-([0-9A-Fa-f]{4})-([0-9A-Fa-f]{4})", name)
    return {"device": mm.group(1).upper(), "peer": mm.group(2).upper()} if mm else {}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Parse plcstat link-statistics output.")
    ap.add_argument("input", help="capture file ('-' for stdin)")
    ap.add_argument("--json", help="write full capture JSON here")
    ap.add_argument("--metrics", action="store_true", help="print flattened Prometheus-style metrics")
    args = ap.parse_args(argv)

    if args.input == "-":
        text = sys.stdin.read()
    else:
        with open(args.input, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    cap = parse(text)
    cap["meta"] = {"mode": "linkstats",
                   "captured_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
                   **_meta_from_name(args.input if args.input != "-" else "")}

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(cap, fh, indent=2)
    if args.metrics:
        for k, v in to_metrics(cap).items():
            print(f"{k} {v}")
    if not (args.json or args.metrics):
        json.dump(cap, sys.stdout, indent=2)
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
