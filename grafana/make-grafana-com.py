#!/usr/bin/env python3
"""Derive the grafana.com version of the dashboard from pln-monitor.json.

grafana.com's dashboard library expects the "exported for sharing externally"
format: an __inputs section naming the data source to choose on import, and a
__requires section listing the Grafana version, data source and panel types the
dashboard needs. pln-monitor.json (for local import and file provisioning) has
neither. This script adds them and changes nothing else: the dashboard keeps its
Data source menu, which defaults to the data source chosen on import.

    python3 grafana/make-grafana-com.py            # write pln-monitor.grafana-com.json
    python3 grafana/make-grafana-com.py --check    # exit 1 if it is out of date

Edit pln-monitor.json, never the generated file; tests/run.sh runs --check.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "pln-monitor.json")
OUT = os.path.join(HERE, "pln-monitor.grafana-com.json")
MIN_GRAFANA = "10.0.0"
PANEL_NAMES = {"stat": "Stat", "table": "Table", "timeseries": "Time series", "row": "Row"}


def panels(items):
    for p in items:
        yield p
        yield from panels(p.get("panels", []))


def build(dash: dict) -> dict:
    types = sorted({p["type"] for p in panels(dash["panels"]) if p["type"] != "row"})
    unknown = [t for t in types if t not in PANEL_NAMES]
    if unknown:
        raise SystemExit(f"add a display name for panel type(s) {unknown} to PANEL_NAMES")
    body = dict(dash)
    body["id"] = None
    for v in body["templating"]["list"]:
        if v["type"] == "datasource":
            # replaced on import by the data source the importer picks
            v["current"] = {"selected": False, "text": "${DS_PROMETHEUS}", "value": "${DS_PROMETHEUS}"}
            v["options"] = []
    out = {
        "__inputs": [{"name": "DS_PROMETHEUS", "label": "Prometheus",
                      "description": "The Prometheus data source that scrapes pln-monitor",
                      "type": "datasource", "pluginId": "prometheus", "pluginName": "Prometheus"}],
        "__elements": {},
        "__requires": [{"type": "grafana", "id": "grafana", "name": "Grafana", "version": MIN_GRAFANA},
                       {"type": "datasource", "id": "prometheus", "name": "Prometheus", "version": "1.0.0"}]
                      + [{"type": "panel", "id": t, "name": PANEL_NAMES[t], "version": ""} for t in types],
    }
    out.update(body)
    return out


def main() -> int:
    with open(SRC, encoding="utf-8") as fh:
        text = json.dumps(build(json.load(fh)), indent=2, ensure_ascii=False) + "\n"
    if "--check" in sys.argv[1:]:
        try:
            current = open(OUT, encoding="utf-8").read()
        except FileNotFoundError:
            current = ""
        if current != text:
            print(f"FAIL {os.path.basename(OUT)} is out of date: run python3 grafana/make-grafana-com.py")
            return 1
        print(f"PASS {os.path.basename(OUT)} matches pln-monitor.json")
        return 0
    with open(OUT, "w", encoding="utf-8") as fh:
        fh.write(text)
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
