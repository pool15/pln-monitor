#!/usr/bin/env python3
"""Adapter labels and the times they apply from: the rules (collector/labels.py), their
storage and upgrade from aliases.json (collector.change_labels), and what summaries and
graphs show after a change. Run by tests/run.sh; needs numpy."""
import datetime as dt
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
D = os.path.join(os.environ["PLN_TEST_DIR"], "labels")
os.makedirs(os.path.join(D, "captures"), exist_ok=True)
os.environ.update(PLC_IFACE="test0", PLC_DATA_DIR=D, PLC_TIME_ZONE="Europe/London")
for sub in ("collector", "analysis", "web"):
    sys.path.insert(0, os.path.join(ROOT, sub))
import numpy as np      # noqa: E402
import bundle           # noqa: E402
import collector as c   # noqa: E402
import daily            # noqa: E402
import labels as P      # noqa: E402
import regprofile       # noqa: E402
import webui            # noqa: E402

A, B, C = "02:00:00:00:A0:01", "02:00:00:00:A0:02", "02:00:00:00:A0:03"
UTC = dt.timezone.utc
fails = 0


def check(name, ok, detail=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  [{detail}]"))
    fails += 0 if ok else 1


def T(h, d=10):
    return dt.datetime(2026, 1, d, h, tzinfo=UTC)


NOW = T(20)


def do(h, *acts):
    return P.apply(h, list(acts), NOW)


def refused(name, h, *acts, say=""):
    try:
        do(h, *acts)
        check(name, False, "accepted")
    except ValueError as e:
        check(name, say in str(e), e)


def set_(m, n, t=None):
    return {"do": "set", "mac": m, "label": n, **({"at": t} if t else {})}


# --- the rules
at = P.label_at
h0 = do({}, set_(A, "Attic"), set_(B, "Study"))
check("without a time a label covers everything", at(h0, B, T(1, 1)) == "Study")
h = do(h0, set_(B, "Hall", T(14)))
check("from a time on, earlier data keeps the old label", (at(h, B, T(13)), at(h, B, T(14))) == ("Study", "Hall"))
check("the input isn't changed", at(h0, B) == "Study")
check("changes in a period", P.changes(h, B, T(10), T(20)) == [(T(14), "Study", "Hall")]
      and not P.changes(h, B, T(14), T(20)) and not P.changes(h, B, T(10), T(13)))
check("without a time it replaces the past labels", do(h, set_(B, "Office"))[B] == [{"from": None, "label": "Office"}])
check("another adapter can have a label that's free again", at(do(h, set_(C, "Study", T(15))), C) == "Study")
h2 = do(h, set_(C, "Study", T(15)))
check("changing one adapter's label leaves others alone", at(do(h2, set_(C, "Office", T(16))), B, T(13)) == "Study")
sw = do(h0, set_(A, "Study", T(12)), set_(B, "Attic", T(12)))
check("swap from a time", [at(sw, m, t) for m in (A, B) for t in (T(11), T(13))] == ["Attic", "Study", "Study", "Attic"])
at12 = "2026-01-10T12:00:00Z"
fx = do(sw, *({"do": "edit", "mac": m, "entry": at12, "label": n, "at": T(16)} for m, n in ((A, "Study"), (B, "Attic"))))
check("a swap is corrected as a pair", (at(fx, A, T(15)), at(fx, A, T(16))) == ("Attic", "Study"))
check("a swap is undone as a pair", do(sw, *({"do": "remove", "mac": m, "entry": at12} for m in (A, B))) == h0)
check("swap for everything", do(h0, set_(A, "Study"), set_(B, "Attic")) ==
      {A: [{"from": None, "label": "Study"}], B: [{"from": None, "label": "Attic"}]})
check("removing a label", P.current(do(h0, set_(B, ""))) == {A: "Attic"})
un = do(h0, set_(B, "", T(16)))
check("removing it from a time on", (at(un, B, T(15)), at(un, B)) == ("Study", ""))
check("changed again at the same time", do(h, set_(B, "Hallway", T(14)))[B][1:] ==
      [{"from": "2026-01-10T14:00:00Z", "label": "Hallway"}])
check("and changed back", do(h, set_(B, "Study", T(14))) == h0)
refused("duplicate label", h0, set_(C, "study"), say="can't both be")
refused("duplicate from a time", h0, set_(C, "Study", T(12)), say="can't both be")
refused("duplicate in the past", h2, {"do": "edit", "mac": C, "entry": "2026-01-10T15:00:00Z", "label": "Study",
                                       "at": T(13)}, say="can't both be")
refused("covering a time when another adapter had it", h, set_(C, "Study"), say="until 2026-01-10T14")
refused("in the future", h0, set_(B, "Hall", T(21)), say="future")
refused("before the last change", h, set_(B, "Shed", T(13)), say="only started")
refused("removing the first label", h, {"do": "remove", "mac": B, "entry": None}, say="first label")
refused("an entry that has gone", h, {"do": "remove", "mac": B, "entry": "2026-01-01T00:00:00Z"}, say="reload")
e = do(h, {"do": "edit", "mac": B, "entry": "2026-01-10T14:00:00Z", "label": "Hall", "at": T(12)})
check("correcting a time", at(e, B, T(13)) == "Hall")
check("removing an entry", do(h, {"do": "remove", "mac": B, "entry": "2026-01-10T14:00:00Z"}) == h0)
old = {A: [{"from": None, "label": "Same"}], B: [{"from": None, "label": "Same"}]}
check("duplicates from before 0.2.0 don't block other changes", at(do(old, set_(C, "Hall")), C) == "Hall")
for bad in ([], "x", [{"from": "2026-01-01T00:00:00Z", "label": "a"}], [{"from": None, "label": 1}], [{"from": None, "label": None}],
            [{"from": None, "label": "a"}, {"from": "nonsense", "label": "b"}], [{"from": None, "label": "a\x1b"}]):
    try:
        P.check(bad, c.clean_alias)
        check(f"malformed labels refused: {bad!r:.40}", False)
    except ValueError:
        check(f"malformed labels refused: {bad!r:.40}", True)

# --- storage, upgrade, display zone
with open(c.ALIAS_FILE, "w") as fh:
    json.dump({A: "Attic", B: "Study"}, fh)
check("aliases from before 0.2.0 are read", c.load_aliases() == {A: "Attic", B: "Study"})
c.change_labels([{"do": "set", "mac": B, "label": "Hall", "at": "2025-07-01T14:00"}])
check("times are in the display zone (BST)", c.load_labels()[B][1]["from"] == "2025-07-01T13:00:00Z", c.load_labels())
check("aliases.json keeps the current labels", json.load(open(c.ALIAS_FILE)) == {A: "Attic", B: "Hall"})
before = open(c.LABELS_FILE).read()
c.change_labels([{"do": "set", "mac": B, "label": "Landing"}], preview=True)
check("a preview changes nothing", open(c.LABELS_FILE).read() == before)
for bad in (None, [], [{}], [{"do": "set", "mac": "x"}], [{"do": "set", "mac": B, "label": "Q", "at": "soon"}],
            [{"do": "set", "mac": B, "label": "Q", "at": ""}], [{"do": "set", "mac": B}], [{"do": "edit", "mac": B, "label": "Q", "entry": 3}]):
    try:
        c.change_labels(bad)
        check(f"bad request refused: {bad!r:.50}", False)
    except ValueError:
        check(f"bad request refused: {bad!r:.50}", open(c.LABELS_FILE).read() == before)
c.save_aliases({B: "Landing", C: "Shed"})
hh = c.load_labels()
check("/api/aliases: a change applies from now, a first label to everything",
      [e["label"] for e in hh[B]] == ["Study", "Hall", "Landing"] and hh[C] == [{"from": None, "label": "Shed"}], hh)
c.save_aliases({B: "Shed", C: "Landing"})
check("/api/aliases can exchange two", c.load_aliases() == {A: "Attic", B: "Shed", C: "Landing"})

# --- the daily analysis: 24 h of captures, Study -> Hall at 14:00
rng = np.random.default_rng(1)
freq = 1.80664 + np.arange(2700) / daily.CARRIERS_PER_MHZ


def capture(a, b, t):
    s = rng.integers(7, 10, (len(freq), 6))
    f = os.path.join(c.CAPTURE_DIR, f"{a.replace(':', '')}_{b.replace(':', '')}-{t:%Y%m%dT%H%M%SZ}-auto.csv")
    with open(f, "w") as fh:
        fh.write("carrier,freq_mhz,s0,s1,s2,s3,s4,s5,bits_mean\n")
        fh.writelines(f"{i},{freq[i]:.5f},{','.join(map(str, r))},{r.mean():.4f}\n" for i, r in enumerate(s))
    return f


for k in range(48):
    capture(A, B, T(20) - dt.timedelta(minutes=30 * k + 5))
_d, profs = regprofile.load_all()
daily.render_chart = lambda *a, **k: None
daily._backend = c


def analyse(hist):
    return daily.run_analysis(c.CAPTURE_DIR, os.path.join(D, "analysis"), profs[_d], profs, end=T(20), hist=hist)


changed = {A: [{"from": None, "label": "Attic"}],
           B: [{"from": None, "label": "Study"}, {"from": "2026-01-10T14:00:00Z", "label": "Hall"}]}
same = {A: changed[A], B: changed[B][:1]}
r = analyse(changed)
ln = daily.render_result(r, UTC, changed)["links"][0]
check("a changed label leaves no captures out", ln["stats"]["captures"] == 48, ln["stats"]["captures"])
check("the summary shows the newest label and says it changed", ln["peer_name"] == "Hall"
      and ln["label_note"] == "Hall was labelled Study until 2026-01-10 14:00 UTC.", ln.get("label_note"))
ln = daily.render_result(r, UTC, same)["links"][0]
check("no note without a change", ln["peer_name"] == "Study" and "label_note" not in ln)
before24 = {A: changed[A], B: [changed[B][0], {"from": "2026-01-09T19:00:00Z", "label": "Hall"}]}
check("or if it changed before the 24 hours", "label_note" not in daily.render_result(r, UTC, before24)["links"][0])
later = {A: changed[A], B: [changed[B][0], {"from": "2026-01-10T21:00:00Z", "label": "Hall"}]}
ln = daily.render_result(r, UTC, later)["links"][0]
check("a later change leaves the summary alone", ln["peer_name"] == "Study" and "label_note" not in ln)
ln = daily.render_result(r, UTC, do(same, set_(B, "Office")))["links"][0]
check("a change for everything reaches past summaries", ln["peer_name"] == "Office")
check("an unknown adapter keeps its stored label", daily.render_result(r, UTC)["links"][0]["peer_name"] == "Hall")
f = {"level": "note", "msg": "noise_near", "tag": f"noise near @{B}@", "p": {"band": "10–14", "rx": f"@{B}@", "lo": 1, "hi": 2}}
r["links"][0].update(findings=[f], headline_idx=0, tags=[f["tag"]])
ln = daily.render_result(r, UTC, changed)["links"][0]
check("labels inside findings follow too", "Hall" in ln["headline"] and ln["tags"] == ["noise near Hall"]
      and "@" not in ln["headline"], ln)

# --- graphs
webui._backend = c
c._store_labels(changed)
caps = c.list_captures(A, B)
check("an older capture shows the label it had", webui._dated_label(caps[0]).endswith("Attic → Study")
      and "→" not in webui._dated_label(caps[-1]), webui._dated_label(caps[0]))
check("a preview counts what it relabels", c.change_labels([{"do": "remove", "mac": B, "entry": "2026-01-10T14:00:00Z"}],
                                                           preview=True)["captures"] == 12)

# --- export and import
bundle.init(c)
z = os.path.join(D, "x.zip")
bundle.export(z, "config")
plan = bundle.check(z, "config")
check("re-importing the same labels conflicts with nothing", plan["conflicts"] == [], plan["conflicts"])
bundle.cancel(plan["id"])
c._store_labels({A: changed[A], B: [{"from": None, "label": "Porch"}], C: [{"from": None, "label": "Study"}]})
plan = bundle.check(z, "config")
con = plan["conflicts"]
check("different labels are one conflict, described", len(con) == 1 and con[0]["name"] == B
      and "Hall since" in con[0]["imported"] and "Study" in con[0]["imported"], con)
rep = bundle.apply(plan["id"], {}, "imported")
check("an import can't give two adapters one label", rep["kept"] == 1 and "another adapter" in rep["notes"][0]
      and c.load_aliases()[B] == "Porch", rep)
c._store_labels({A: changed[A], B: [{"from": None, "label": "Porch"}]})
plan = bundle.check(z, "config")
rep = bundle.apply(plan["id"], {}, "imported")
check("labels are imported with their times", c.load_labels() == changed, c.load_labels())
for bad in (b"[]", b'{"x": []}', b'{"02:00:00:00:A0:01": [{"from": "2026", "label": "a"}]}', b"{"):
    try:
        bundle._check_labels(bad)
        check(f"malformed labels.json refused: {bad[:30]!r}", False)
    except bundle.BundleError:
        check(f"malformed labels.json refused: {bad[:30]!r}", True)

print("FAILS:", fails)
sys.exit(1 if fails else 0)
