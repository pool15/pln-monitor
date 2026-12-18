#!/usr/bin/env python3
"""Parse `plcstat -t` topology output into structured data + Prometheus metrics.

`plcstat -t` (Topology2 in open-plc-utils) enumerates every adapter the local
vantage can see on the powerline network, one row per member:

  P/L NET TEI ------ MAC ------ ------ BDA ------  TX  RX CHIPSET FIRMWARE
  LOC CCO 001 02:00:00:00:A0:01 02:00:00:00:B0:01 n/a n/a QCA7500 MAC-QCA7500-2.11...
  REM STA 005 02:00:00:00:A0:02 02:00:00:00:B0:02 160 175 QCA7500 MAC-QCA7500-2.11...

Columns:
  P/L      LOC (this adapter) or REM (a remote station)
  NET      CCO (central coordinator) or STA (station) role
  TEI      terminal equipment identifier (network-assigned, volatile)
  MAC      the adapter's MAC
  BDA      bridged device address -- the host/NIC behind the adapter
  TX / RX  negotiated PHY rates (Mbps); 'n/a' for the local adapter
  CHIPSET  e.g. QCA7500
  FIRMWARE e.g. MAC-QCA7500-2.11.0.43-00-20210223-CS

PHY rates here are the topology's negotiated rates (a coarse health signal);
the fine-grained error/throughput counters come from linkstats_parse.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import sys


def _rate(tok: str):
    return None if tok.lower() in ("n/a", "na", "-", "") else int(tok)


def parse(text: str) -> dict:
    members: list[dict] = []
    errors: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        # header row
        if s.startswith("P/L") or ("TEI" in s and "MAC" in s and "FIRMWARE" in s):
            continue
        if "refused request" in s or "Invalid argument" in s or "Bad " in s:
            errors.append(s)
            continue
        # firmware is the trailing token and never contains spaces; split 9 fields
        t = s.split(None, 8)
        if len(t) < 9 or t[0] not in ("LOC", "REM"):
            continue
        members.append({
            "location": t[0],                 # LOC | REM
            "role": t[1],                     # CCO | STA
            "tei": int(t[2]) if t[2].isdigit() else t[2],
            "mac": t[3].upper(),
            "bda": t[4].upper(),
            "tx_phy_mbps": _rate(t[5]),
            "rx_phy_mbps": _rate(t[6]),
            "chipset": t[7],
            "firmware": t[8].strip(),
        })
    local = next((m for m in members if m["location"] == "LOC"), None)
    return {"members": members, "local": local,
            "stations": [m for m in members if m["location"] == "REM"],
            "errors": errors}


def to_metrics(cap: dict) -> list[tuple[str, dict, float]]:
    """Flatten to Prometheus series as (name, labels, value) tuples.

    Descriptive, high-cardinality fields live on a value-1 *_info metric;
    numeric gauges carry only the adapter MAC so series stay stable even as
    the (volatile) TEI changes.
    """
    out: list[tuple[str, dict, float]] = []
    out.append(("plc_member_count", {}, float(len(cap["members"]))))
    out.append(("plc_station_count", {}, float(len(cap["stations"]))))
    for m in cap["members"]:
        labels = {"mac": m["mac"]}
        out.append(("plc_station_info", {
            "mac": m["mac"], "bda": m["bda"], "tei": str(m["tei"]),
            "location": m["location"], "role": m["role"],
            "chipset": m["chipset"], "firmware": m["firmware"],
        }, 1.0))
        # a member is reachable if it reports PHY rates (local adapter reports n/a)
        if m["tx_phy_mbps"] is not None:
            out.append(("plc_tx_phy_rate_mbps", labels, float(m["tx_phy_mbps"])))
        if m["rx_phy_mbps"] is not None:
            out.append(("plc_rx_phy_rate_mbps", labels, float(m["rx_phy_mbps"])))
        if m["location"] == "REM":
            up = 1.0 if (m["tx_phy_mbps"] or m["rx_phy_mbps"]) else 0.0
            out.append(("plc_link_up", labels, up))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Parse plcstat -t topology output.")
    ap.add_argument("input", help="capture file ('-' for stdin)")
    ap.add_argument("--json", help="write full capture JSON here")
    ap.add_argument("--metrics", action="store_true", help="print flattened metrics")
    args = ap.parse_args(argv)

    if args.input == "-":
        text = sys.stdin.read()
    else:
        with open(args.input, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    cap = parse(text)
    cap["meta"] = {"mode": "topology",
                   "captured_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")}

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(cap, fh, indent=2)
    if args.metrics:
        for name, labels, value in to_metrics(cap):
            lbl = "{" + ",".join(f'{k}="{v}"' for k, v in labels.items()) + "}" if labels else ""
            print(f"{name}{lbl} {value:g}")
    if not (args.json or args.metrics):
        json.dump(cap, sys.stdout, indent=2)
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
