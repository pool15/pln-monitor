#!/usr/bin/env python3
"""Per-link link statistics (collector.poll_links and link_stats): totals, the recent
window, counter resets, adapters leaving, and failed reads. Run by tests/run.sh."""
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.update(PLC_IFACE="test0", PLC_DATA_DIR=os.path.join(os.environ["PLN_TEST_DIR"], "links"))
sys.path.insert(0, os.path.join(ROOT, "collector"))
import collector as c  # noqa: E402

A, B, C = "02:00:00:00:A0:01", "02:00:00:00:A0:02", "02:00:00:00:A0:03"
with open(os.path.join(ROOT, "samples", "linkstats-peer.txt"), encoding="utf-8") as fh:
    SAMPLE = fh.read()
fails = 0


def check(name, ok, detail=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  [{detail}]"))
    fails += 0 if ok else 1


calls = []
reply = {B: SAMPLE, C: SAMPLE}


def fake(args, timeout=None):
    calls.append(args)
    return reply[args[-1]]


c.run_cmd = fake
c._discovered.update(local=A, stations=[B, C])
c.poll_links()
check("one read for each remote adapter", [a[-1] for a in calls] == [B, C] and "CSMA-PEER" in calls[0], calls)
ln = c.link_stats()
check("totals", ln[0]["total"]["rx"]["err"] == 0.117 and ln[0]["total"]["slots"][4]["err"] == 0.4736, ln[0])
check("no recent figures from one sample", ln[0]["recent"] is None, ln[0])

m = {(n, lab["mac"]): v for n, lab, v in c._buckets["links"]}
check("four counters per link", len(m) == 8 and m["plc_link_tx_pbs_fail_total", B] == 68971
      and m["plc_link_rx_pbs_pass_total", C] == 108713, m)
check("counters have help and type", all(n in c.META for n, _ in m))
check("a link not read lately drops out", c._link_metrics(time.time() + 600) == [])

c._links.clear()
now = time.time()


def counters(n, bad=0.1):
    return {"tx": [n, 0], "rx": [n, int(n * bad)], "slots": [[n, 0]] * 6, "rates": [100] * 6}


for k in range(31):                                  # a sample a minute for half an hour
    c._link_sample(B, now - (30 - k) * 60, counters(1000 * (k + 1)))
r = c.link_stats()[0]
check("recent covers 15 minutes", r["recent_s"] == 900 and r["recent"]["tx"]["pbs"] == 15000, r)
c._link_sample(B, now, counters(1000 * 31 + 50))
r = c.link_stats()[0]
c._link_sample(B, now + 60, counters(500))
r = c.link_stats()[0]
check("a counter reset starts the history again", r["recent"] is None and r["total"]["tx"]["pbs"] == 500, r)
c._link_sample(B, now + 120, counters(550))
check("little traffic gives no error rate", c.link_stats()[0]["recent"]["tx"]["err"] is None)
for k in range(200):
    c._link_sample(B, now + 200 + 60 * k, counters(1000 + k))
check("an hour of samples kept", len(c._links[B]) == 61, len(c._links[B]))

reply[B] = "plcstat: refused request\n"
n = len(c._links[B])
c.poll_links()
check("a failed read keeps the last figures", len(c._links[B]) == n and len(c._links[C]) == 1)
c._discovered["stations"] = [C]
c.poll_links()
check("its counters are dropped too", {lab["mac"] for _, lab, _ in c._buckets["links"]} == {C})
check("an adapter that left is dropped", [x["mac"] for x in c.link_stats()] == [C])

print("FAILS:", fails)
sys.exit(1 if fails else 0)
