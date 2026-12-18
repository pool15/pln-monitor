#!/usr/bin/env python3
"""The all-links counter guard (collector._CounterGuard).

The adapter's all-links link statistics are sums over its current links, so they
fall when a remote adapter leaves. The collector must export them as counters that
never fall, across collector restarts too, and save its state on SIGTERM.
Run by tests/run.sh; needs PLN_TEST_DIR.
"""
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "collector"))
import collector  # noqa: E402

fails = 0


def check(name, ok, detail=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  [{detail}]"))
    fails += 0 if ok else 1


D = os.path.join(os.environ["PLN_TEST_DIR"], "counters")
os.makedirs(D, exist_ok=True)
F = os.path.join(D, "counter-offsets.json")
DEV = "02:00:00:00:A0:01"


def m(pbs, mpdu, pct=1.5):
    return {"plc_tx_pbs_pass_total": pbs, "plc_tx_mpdu_ackd_total": mpdu, "plc_rx_fec_ber_pct": pct}


g = collector._CounterGuard(F)
a = g.apply(DEV, m(1000, 100))
check("first reading passes through", a["plc_tx_pbs_pass_total"] == 1000 and a["plc_tx_mpdu_ackd_total"] == 100, a)
a = g.apply(DEV, m(1500, 150))
check("rising readings pass through", a["plc_tx_pbs_pass_total"] == 1500, a)
a = g.apply(DEV, m(400, 40))          # an adapter left: its link's counts drop out
check("a fall is carried forward (no drop in the export)",
      a["plc_tx_pbs_pass_total"] == 1500 and a["plc_tx_mpdu_ackd_total"] == 150, a)
check("the fall is counted", a["plc_linkstats_counter_drops_total"] == 1, a)
check("gauges are left alone", a["plc_rx_fec_ber_pct"] == 1.5, a)
a = g.apply(DEV, m(600, 60))
check("traffic after a fall adds on", a["plc_tx_pbs_pass_total"] == 1700, a)
check("the offset was saved straight away", os.path.exists(F))
a = g.apply(DEV, m(5, 1))             # the local adapter restarted
check("a restart of the adapter is carried forward too", a["plc_tx_pbs_pass_total"] == 1700, a)
a = g.apply(DEV, m(105, 11))
g.save()

g2 = collector._CounterGuard(F)       # collector restarted
a = g2.apply(DEV, m(205, 21))
check("offsets survive a collector restart", a["plc_tx_pbs_pass_total"] == 1900, a)
check("drop count starts again from 0 after a restart", a["plc_linkstats_counter_drops_total"] == 0, a)
g2.save()
g3 = collector._CounterGuard(F)       # a fall while the collector was down
a = g3.apply(DEV, m(50, 5))
check("a fall during downtime is caught at startup", a["plc_tx_pbs_pass_total"] == 1900, a)

with open(F, "w") as fh:
    fh.write("{not json")
g4 = collector._CounterGuard(F)
a = g4.apply(DEV, m(70, 7))
check("an unreadable offsets file means starting afresh", a["plc_tx_pbs_pass_total"] == 70, a)
with open(F, "w") as fh:
    json.dump({"version": 1, "counters": {"x|y": {"raw": -1, "offset": "z"}, "ok|plc_a_total": {"raw": 1, "offset": 2}}}, fh)
g5 = collector._CounterGuard(F)
check("bad entries are ignored, good ones kept", list(g5.state) == ["ok|plc_a_total"], g5.state)

s, _ = collector.build_linkstats(open(os.path.join(ROOT, "samples", "linkstats.txt"), encoding="utf-8").read(), DEV)
check("without a guard (sample rendering) nothing changes",
      not any(n == "plc_linkstats_counter_drops_total" for n, _, _ in s))

# SIGTERM saves the offsets (docker stop)
data = os.path.join(D, "svc")
os.makedirs(data, exist_ok=True)
env = dict(os.environ, PATH=os.path.join(ROOT, "tests", "fakebin") + os.pathsep + os.environ["PATH"],
           PLC_IFACE="test0", PLC_DATA_DIR=data, PLC_BIND="127.0.0.1", PLC_WEB_PORT="18083",
           PLC_METRICS_PORT="19083", PLC_SPECTRAL_INTERVAL="0", PLC_XCHECK_INTERVAL="0", PLC_ANALYSIS_TIME="")
p = subprocess.Popen([sys.executable, os.path.join(ROOT, "collector", "collector.py")], env=env,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
body = ""
for _ in range(60):
    try:
        body = urllib.request.urlopen("http://127.0.0.1:19083/metrics", timeout=2).read().decode()
        break
    except OSError:
        time.sleep(0.5)
check("the drop counter is exported", "plc_linkstats_counter_drops_total{" in body)
p.send_signal(signal.SIGTERM)
try:
    rc = p.wait(timeout=10)
except subprocess.TimeoutExpired:
    p.kill()
    rc = "timeout"
check("SIGTERM stops the collector cleanly", rc == 0, rc)
saved = os.path.join(data, "counter-offsets.json")
check("SIGTERM leaves the offsets saved", os.path.exists(saved) and
      json.load(open(saved, encoding="utf-8"))["counters"], saved)

print(f"FAILS: {fails}")
sys.exit(1 if fails else 0)
