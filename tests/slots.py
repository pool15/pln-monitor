#!/usr/bin/env python3
"""Mains-cycle slot and stale-capture findings (analysis/daily.py), on synthetic captures
with known weaknesses, and the repeat notice on manual captures (collector.py).
Run by tests/run.sh; needs PLN_TEST_DIR and numpy.
"""
import datetime as dt
import json
import os
import stat
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
D = os.path.join(os.environ["PLN_TEST_DIR"], "slots")
os.makedirs(D, exist_ok=True)
os.environ.update(PLC_IFACE="test0", PLC_DATA_DIR=D, PLC_PLCTONE=os.path.join(D, "plctone"))
for sub in ("collector", "analysis"):
    sys.path.insert(0, os.path.join(ROOT, sub))
import numpy as np      # noqa: E402
import collector        # noqa: E402
import daily            # noqa: E402
import regprofile       # noqa: E402

A, B, C = "02:00:00:00:A0:01", "02:00:00:00:A0:02", "02:00:00:00:A0:03"
UTC = dt.timezone.utc
END = dt.datetime(2026, 1, 2, 0, 0, tzinfo=UTC)
FREQ = 1.80664 + np.arange(2700) / daily.CARRIERS_PER_MHZ
_default, PROFILES = regprofile.load_all()
NOTCH = daily._mask(FREQ, [(b["lo"], b["hi"]) for b in PROFILES[_default].bands if b.get("kind") == "notch"],
                    PROFILES[_default].guard_mhz)
fails = 0


def check(name, ok, detail=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  [{detail}]"))
    fails += 0 if ok else 1


def write(folder, a, b, shape=None, n=96, repeat=(), seed=1):
    """n captures over 24 h of about 8 bits/carrier; shape(bits, hour) weakens slots."""
    rng = np.random.default_rng(seed)
    os.makedirs(folder, exist_ok=True)
    prev = None
    for k in range(n):
        t = END - dt.timedelta(minutes=(n - k) * 24 * 60 / n)
        s = rng.integers(7, 10, (len(FREQ), 6)).astype(float)
        if shape:
            shape(s, t.hour)
        s[NOTCH] = 0                                  # as real adapters do
        s = prev if k in repeat else np.rint(s).astype(int)
        prev = s
        name = f"{a.replace(':', '')}_{b.replace(':', '')}-{t:%Y%m%dT%H%M%SZ}-auto.csv"
        with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
            fh.write("carrier,freq_mhz,s0,s1,s2,s3,s4,s5,bits_mean\n")
            for i, r in enumerate(s):
                fh.write(f"{i},{FREQ[i]:.5f},{','.join(map(str, r))},{r.mean():.4f}\n")


def analyse(folder):
    res = daily.run_analysis(folder, folder + "-out", PROFILES[_default], PROFILES, end=END)
    json.dumps(res)                                   # must be storable
    return {(ln["anchor"], ln["peer"]): ln for ln in daily.render_result(res, UTC)["links"]}


def msgs(ln, *names):
    return [f for f in ln["findings"] if f["msg"] in names]


daily.render_chart = lambda *a, **k: None             # not under test here


def broad(s, hour):
    s[:, 4] *= 0.4 if 16 <= hour < 20 else 0.7


def narrow(s, _hour):
    s[(FREQ > 10) & (FREQ < 26), 2] *= 0.3


# --- a broadband weak slot on one of two links, worse in the late afternoon
d = os.path.join(D, "one")
write(d, A, B, broad)
write(d, A, C, seed=2)
r = analyse(d)
w = msgs(r[A, B], "slot_weak")
check("weak slot found, and only that one", [f["p"]["slot"] for f in w] == [4], w)
check("reported as broadband", w and "most of the spectrum" in w[0]["text"], w)
sw = msgs(r[A, B], "slot_swing")
check("time of day reported", sw and sw[0]["p"]["lo_when"] == "16:00–20:00", sw)
check("other link named as unaffected", len(msgs(r[A, B], "slot_only")) == 1, r[A, B]["findings"])
check("even link reported as balanced", len(msgs(r[A, C], "slots_even")) == 1 and not msgs(r[A, C], "slot_weak"))
check("even link keeps its level and headline", r[A, C]["level"] == "info" and "Stable link" in r[A, C]["headline"],
      r[A, C]["headline"])
check("tag set on the weak link", "weak mains-cycle slot 4" in r[A, B]["tags"], r[A, B]["tags"])
check("no stale finding on live links", not any(msgs(x, "stale", "stale_most") for x in r.values()))

# --- the same slot weak on two links; a reverse direction isn't another link
d = os.path.join(D, "two")
write(d, A, B, broad)
write(d, A, C, broad, seed=2)
r = analyse(d)
check("shared slot reported on both links", all(msgs(x, "slot_shared") for x in r.values()))
d = os.path.join(D, "rev")
write(d, A, B, broad)
write(d, B, A, broad, seed=2)
r = analyse(d)
check("reverse direction not counted as another link",
      not any(msgs(x, "slot_shared", "slot_only") for x in r.values()))

# --- a band-limited weak slot
d = os.path.join(D, "band")
write(d, A, B, narrow)
w = msgs(analyse(d)[A, B], "slot_weak")
check("band-limited weak slot names its bands", w and w[0]["p"]["slot"] == 2 and "10–14" in w[0]["p"]["scope"], w)

# --- stale captures
d = os.path.join(D, "few")
write(d, A, B, repeat=(10, 11, 12))
s = msgs(analyse(d)[A, B], "stale")
check("a few repeats counted", s and s[0]["p"]["n"] == 3 and s[0]["level"] == "info", s)
d = os.path.join(D, "most")
write(d, A, B, repeat=range(1, 96))
ln = analyse(d)[A, B]
check("an idle link isn't called stable", ln["headline"].startswith("Captures identical") and
      "stale captures" in ln["tags"] and not msgs(ln, "margin_info"), (ln["headline"], ln["tags"]))

# --- too few captures; dead link; unreadable file
d = os.path.join(D, "reduced")
write(d, A, B, broad, n=4)
check("reduced summary has no slot findings", not msgs(analyse(d)[A, B], "slot_weak", "slots_even"))
d = os.path.join(D, "dead")
write(d, A, B, lambda s, _h: s.fill(0))
check("a dead link is handled", analyse(d)[A, B]["level"] == "warn")
d = os.path.join(D, "bad")
write(d, A, B, n=20)
with open(os.path.join(d, "02000000A001_02000000A002-20260101T120001Z-auto.csv"),
          "w") as fh:
    fh.write("carrier,freq_mhz,s0\n1,2.0")
check("a half-written capture is skipped", analyse(d)[A, B]["stats"]["captures"] == 20)

# --- a manual capture that repeats the last one says so
tool = os.environ["PLC_PLCTONE"]
sample = os.path.join(ROOT, "samples", "tonemap-A001-A002.txt")
with open(tool, "w") as fh:
    fh.write(f'#!/bin/sh\nif [ -f "{D}/other" ]; then sed "0,/,08/s//,07/" "{sample}"; else cat "{sample}"; fi\n')
os.chmod(tool, os.stat(tool).st_mode | stat.S_IXUSR)
collector._discovered.update(local=A, stations=[B])
r1 = collector.capture_tonemap(A, B)
time.sleep(1.1)
r2 = collector.capture_tonemap(A, B)
time.sleep(1.1)
open(os.path.join(D, "other"), "w").close()
r3 = collector.capture_tonemap(A, B)
check("first capture repeats nothing", r1["ok"] and r1["repeats"] is None, r1)
check("identical capture reported", r2["ok"] and r2["repeats"], r2)
check("changed capture not reported", r3["ok"] and r3["repeats"] is None, r3)

print("FAILS:", fails)
sys.exit(1 if fails else 0)
