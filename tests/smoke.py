"""Smoke test: the collector starts, polls the (fake) tools and serves every page and
endpoint a user or Prometheus would touch. Run by tests/run.sh against server B
(no token); also usable against any running collector:

    PLN_TEST_PORT_B=8080 PLN_TEST_METRICS_B=9712 python3 tests/smoke.py
"""
import http.client
import json
import os
import sys
import time

WEB = int(os.environ["PLN_TEST_PORT_B"])
METRICS = int(os.environ["PLN_TEST_METRICS_B"])
HOST = os.environ.get("PLN_TEST_HOST", "127.0.0.1")
LOCAL, PEER = "02:00:00:00:A0:01", "02:00:00:00:A0:02"
fails = 0


def get(port, path):
    c = http.client.HTTPConnection(HOST, port, timeout=60)
    c.request("GET", path)
    r = c.getresponse()
    return r.status, dict(r.getheaders()), r.read()


def check(name, cond, extra=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"  [{str(extra)[:300]}]" if not cond else ""))
    fails += 0 if cond else 1


# wait for the server, then for the first topology poll
for _ in range(60):
    try:
        s, _, d = get(WEB, "/api/state")
        if s == 200 and json.loads(d).get("anchor") == LOCAL:
            break
    except OSError:
        pass
    time.sleep(1)

s, h, d = get(WEB, "/")
check("web UI page served", s == 200 and b"<html" in d.lower() and "text/html" in h.get("Content-Type", ""), s)
s, _, d = get(WEB, "/api/state")
st = json.loads(d) if s == 200 else {}
check("state finds the local adapter", st.get("anchor") == LOCAL, d[:200])
s, _, d = get(WEB, "/api/status")
check("status page data", s == 200 and isinstance(json.loads(d), dict), s)
for _ in range(20):                      # read once discovery has run
    ln = json.loads(get(WEB, "/api/status")[2]).get("links", [])
    if ln:
        break
    time.sleep(1)
check("per-link statistics", [x["mac"] for x in ln] == [PEER] and ln[0]["total"]["tx"]["pbs"] > 0
      and len(ln[0]["total"]["slots"]) == 6, ln)
s, _, d = get(WEB, "/api/map")
mp = json.loads(d) if s == 200 else {}
check("network map has both adapters", s == 200 and {n.get("mac") for n in mp.get("nodes", [])} >= {LOCAL, PEER},
      d[:300])
s, _, d = get(WEB, "/api/map?mesh=1")
check("network map, all pairs", s == 200, s)
s, _, d = get(WEB, "/api/settings")
check("settings", s == 200 and json.loads(d).get("settings"), d[:200])
s, h, d = get(WEB, "/api/example.png")
check("example plot renders (matplotlib)", s == 200 and d[:8] == b"\x89PNG\r\n\x1a\n", f"{s} {d[:200]}")
s, _, d = get(WEB, f"/api/captures?anchor={LOCAL}&peer={PEER}")
check("capture list", s == 200 and "captures" in json.loads(d), d[:200])

s, h, d = get(METRICS, "/metrics")
text = d.decode()
check("metrics served as Prometheus text", s == 200 and h.get("Content-Type", "").startswith("text/plain"), h)
for name in ("plc_up 1", "plc_member_count 2", "plc_collector_info{", "plc_station_info{", "plc_link_up{",
             "plc_tx_phy_rate_mbps{", "plc_rx_pbs_pass_total{", 'plc_poll_ok{source="topology"} 1'):
    check(f"metric present: {name}", name in text)
check("every family has HELP and TYPE",
      all(f"# TYPE {n} " in text and f"# HELP {n} " in text
          for n in {ln.split("{")[0].split(" ")[0] for ln in text.splitlines() if ln and not ln.startswith("#")}))
print("FAILS:", fails)
sys.exit(1 if fails else 0)
