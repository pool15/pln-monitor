"""Export/import round trip, malicious-bundle and CLI checks (servers A: PLC_UI_TOKEN set,
B: no token). Run by tests/run.sh after hostile.py, which leaves a capture in B."""
import datetime as dt
import glob
import hashlib
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile

T = os.environ["PLN_TEST_DIR"]
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
A, B = int(os.environ["PLN_TEST_PORT_A"]), int(os.environ["PLN_TEST_PORT_B"])
DA, DB = os.path.join(T, "A"), os.path.join(T, "B")
LOCAL, PEER = "02:00:00:00:A0:01", "02:00:00:00:A0:02"
UI = {"X-PLN-Request": "1"}
TOK = {"X-PLN-Request": "1", "X-PLN-Token": "s3cret"}
fails = 0


def req(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse()
    return r.status, dict(r.getheaders()), r.read()


def check(name, cond, extra=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"  [{str(extra)[:300]}]" if not cond else ""))
    fails += 0 if cond else 1


# ---- populate B with captures (auto: recent + old; manual) and run its analysis ----
cap_dir = os.path.join(DB, "captures")
src = sorted(glob.glob(os.path.join(cap_dir, "*.csv")))[0]
now = dt.datetime.now(dt.timezone.utc)
slug = "02000000A001_02000000A002"
for i in range(20):
    t = now - dt.timedelta(minutes=30 * i + 5)
    shutil.copy(src, os.path.join(cap_dir, f"{slug}-{t:%Y%m%dT%H%M%SZ}-auto.csv"))
s, _, d = req(B, "POST", "/api/analysis/run", None, UI)
for _ in range(60):
    s, _, d = req(B, "GET", "/api/analysis")
    if not json.loads(d)["status"].get("running") and json.loads(d).get("result"):
        break
    time.sleep(1)
check("B has an analysis to export", bool(json.loads(d).get("result")), d[:200])
for i in range(5):                                  # older than 24 h: retention removes on import
    t = now - dt.timedelta(hours=30 + i)
    shutil.copy(src, os.path.join(cap_dir, f"{slug}-{t:%Y%m%dT%H%M%SZ}-auto.csv"))
req(B, "POST", "/api/aliases", json.dumps({LOCAL: "alpha", PEER: "bravo"}).encode(), UI)
req(B, "POST", "/api/settings", json.dumps({"capture_keep": "100", "time_zone": "Europe/London",
                                           "reg_profile": "us-ca"}).encode(), UI)
n_b = len(glob.glob(os.path.join(cap_dir, "*.csv")))
print("B captures:", n_b)

# ---- export from B over HTTP --------------------------------------------------------
s, h, bundle = req(B, "GET", "/api/export?scope=all")
check("export downloads a zip", s == 200 and bundle[:2] == b"PK", s)
check("export filename is safe", h.get("Content-Disposition", "").startswith('attachment; filename="pln-export-'), h)
z = zipfile.ZipFile(io.BytesIO(bundle))
names = z.namelist()
man = json.loads(z.read("manifest.json"))
check("bundle has config + data + manifest", "config/settings.json" in names and "config/aliases.json" in names
      and "config/environment.txt" in names and sum(n.startswith("data/captures/") for n in names) == n_b
      and any(n.startswith("data/analysis/") and n.endswith(".png") for n in names), names[:5])
env = z.read("config/environment.txt").decode()
check("environment.txt present, no token", "PLC_DATA_DIR=" in env and "TOKEN" not in env, env)
check("manifest checksums right", all(hashlib.sha256(z.read(n)).hexdigest() == man["files"][n]["sha256"]
                                     for n in names if n != "manifest.json"))
open(os.path.join(T, "b-export.zip"), "wb").write(bundle)
s, _, d = req(B, "GET", "/api/export?scope=../../x")
check("export with a bad scope -> 400", s == 400, s)

# ---- make conflicts in A ---------------------------------------------------------------
a_caps = os.path.join(DA, "captures")
os.makedirs(a_caps, exist_ok=True)
conflict_name = sorted(n for n in names if n.startswith("data/captures/") and n.endswith("-auto.csv"))[-1].split("/")[-1]
shutil.copy(src, os.path.join(a_caps, conflict_name))
with open(os.path.join(a_caps, conflict_name), "a") as fh:
    fh.write("")                                    # identical first...
data = open(os.path.join(a_caps, conflict_name)).read().replace(",0.0\n", ",0.5\n", 1)
open(os.path.join(a_caps, conflict_name), "w").write(data)   # ...now different
req(A, "POST", "/api/aliases", json.dumps({PEER: "charlie"}).encode(), TOK)
req(A, "POST", "/api/settings", json.dumps({"capture_keep": "50"}).encode(), TOK)

# ---- UI import into A --------------------------------------------------------------------
s, _, d = req(A, "POST", "/api/import?scope=all", bundle, {**TOK, "Content-Type": "application/zip"})
r = json.loads(d)
check("A: bundle checks out", s == 200 and r.get("ok"), d[:300])
plan = r["plan"]
kinds = sorted(c["kind"] for c in plan["conflicts"])
check("A: conflicts are the capture, the alias and the setting", kinds == ["aliases", "captures", "settings"], kinds)
check("A: plan notes the imported value that replaces A's environment value (reg_profile)",
      [(o["key"], o["env_value"], o["imported"]) for o in plan["env_overrides"]] == [("reg_profile", "uk-eu", "us-ca")],
      plan["env_overrides"])
check("A: retention preview counts the 5 old auto captures", plan["retire"]["captures_age"] == 5, plan["retire"])
check("A: plan doesn't expose config values", "settings" not in plan and "aliases" not in plan)
stage = glob.glob(os.path.join(DA, ".import", "*"))
check("A: one staged import", len(stage) == 1, stage)
s, _, d = req(A, "POST", "/api/import/apply", json.dumps({"id": plan["id"], "choices": {}}).encode(), TOK)
check("A: apply with undecided conflicts refused", s == 400 and b"need a decision" in d, d)
s, _, d = req(A, "POST", "/api/import/apply", json.dumps({"id": "../../etc", "choices": {}}).encode(), TOK)
check("A: apply with a bad id refused", s == 400, d)
ch = {c["id"]: ("imported" if c["kind"] != "aliases" else "existing") for c in plan["conflicts"]}
s, _, d = req(A, "POST", "/api/import/apply", json.dumps({"id": plan["id"], "choices": ch}).encode(), TOK)
rep = json.loads(d)
check("A: apply succeeds", s == 200 and rep.get("ok"), d[:300])
rep = rep["report"]
check("A: retention removed the old auto captures", rep["retired"]["captures_age"] == 5, rep)
check("A: alias kept (existing chosen)", json.load(open(os.path.join(DA, "aliases.json")))[PEER] == "charlie")
check("A: other alias added", json.load(open(os.path.join(DA, "aliases.json"))).get(LOCAL) == "alpha")
sset = json.load(open(os.path.join(DA, "settings.json")))
check("A: settings imported", sset.get("capture_keep") == 100 and sset.get("time_zone") == "Europe/London", sset)
check("A: conflicting capture replaced by imported",
      hashlib.sha256(open(os.path.join(a_caps, conflict_name), "rb").read()).hexdigest()
      == man["files"]["data/captures/" + conflict_name]["sha256"])
check("A: analysis day imported", len(glob.glob(os.path.join(DA, "analysis", "*.json"))) == 1
      and glob.glob(os.path.join(DA, "analysis", "*", "*.png")))
check("A: staging cleaned", not glob.glob(os.path.join(DA, ".import", "*")))
s, _, d = req(A, "GET", "/api/settings")
check("A: imported settings live", any(r["key"] == "capture_keep" and r["value"] == 100
                                       for r in json.loads(d)["settings"]))
s, _, d = req(A, "GET", "/api/analysis")
check("A: imported analysis readable", s == 200 and json.loads(d).get("result"), d[:200])
# re-import: everything identical now (except the one alias)
s, _, d = req(A, "POST", "/api/import?scope=all", bundle, {**TOK, "Content-Type": "application/zip"})
p2 = json.loads(d)["plan"]
check("A: re-import shows only the alias conflict (rest identical/retired)",
      [c["kind"] for c in p2["conflicts"]] == ["aliases"], p2["conflicts"])
s, _, d = req(A, "POST", "/api/import/cancel", json.dumps({"id": p2["id"]}).encode(), TOK)
check("A: cancel works and cleans staging", s == 200 and not glob.glob(os.path.join(DA, ".import", "*")))


# ---- settings precedence: saved value, then environment, then default ----------------------
def setting(port, key):
    return next(r for r in json.loads(req(port, "GET", "/api/settings")[2])["settings"] if r["key"] == key)


r = setting(A, "reg_profile")
check("A: imported value beats the environment's", (r["value"], r["source"], r["fallback"], r["fallback_source"])
      == ("us-ca", "ui", "uk-eu", "env"), r)
s, _, d = req(A, "POST", "/api/settings", json.dumps({"reg_profile": None}).encode(), TOK)
r = setting(A, "reg_profile")
check("A: reset returns to the environment's value", s == 200 and json.loads(d)["ok"]
      and (r["value"], r["source"]) == ("uk-eu", "env"), r)
check("A: reset removed the saved value", "reg_profile" not in json.load(open(os.path.join(DA, "settings.json"))))
s, _, d = req(A, "POST", "/api/settings", json.dumps({"reg_profile": "itu-r1"}).encode(), TOK)
r = setting(A, "reg_profile")
check("A: an environment value can be changed in the UI", json.loads(d)["ok"] and (r["value"], r["source"]) == ("itu-r1", "ui"), r)
req(A, "POST", "/api/settings", json.dumps({"reg_profile": None}).encode(), TOK)
s, _, d = req(B, "POST", "/api/settings", json.dumps({"capture_keep": None}).encode(), UI)
r = setting(B, "capture_keep")
check("B: reset with no environment value returns to the default", (r["value"], r["source"]) == (320, "default"), r)
s, _, d = req(B, "POST", "/api/settings", json.dumps({"capture_keep": "100"}).encode(), UI)


# ---- malicious bundles ---------------------------------------------------------------------
def make(members, manifest=None, tweak=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zz:
        files = {}
        for n, data in members:
            zi = zipfile.ZipInfo(n)
            zi.compress_type = zipfile.ZIP_DEFLATED
            if tweak:
                tweak(zi)
            zz.writestr(zi, data)
            files[n] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        m = manifest if manifest is not None else {"format": "pln-monitor-bundle", "version": 1, "files": files}
        zz.writestr("manifest.json", json.dumps(m))
    return buf.getvalue()


good_csv = open(src, "rb").read()
cases = {
    "zip-slip name": make([("data/captures/../../../evil.csv", good_csv)]),
    "absolute name": make([("/etc/passwd", b"x")]),
    "unexpected file": make([("data/captures/run.sh", b"x")]),
    "backslash name": make([("data\\captures\\x.csv", b"x")]),
    "lower-case slug": make([("data/captures/02000000a001_02000000a002-20261112T000000Z-auto.csv", good_csv)]),
    "symlink entry": make([("data/captures/02000000A001_02000000A002-20261112T000000Z-auto.csv", b"/etc/passwd")],
                          tweak=lambda zi: setattr(zi, "external_attr", 0o120777 << 16)),
    "bad checksum": make([("config/aliases.json", b"{}")],
                         manifest={"format": "pln-monitor-bundle", "version": 1,
                                   "files": {"config/aliases.json": {"sha256": "0" * 64}}}),
    "unlisted file": make([("config/aliases.json", b"{}")],
                          manifest={"format": "pln-monitor-bundle", "version": 1, "files": {}}),
    "future version": make([], manifest={"format": "pln-monitor-bundle", "version": 99, "files": {}}),
    "wrong format": make([], manifest={"format": "other", "version": 1, "files": {}}),
    "bad csv": make([("data/captures/02000000A001_02000000A002-20261112T000000Z-auto.csv", b"a,b\n1,2\n")]),
    "csv nan": make([("data/captures/02000000A001_02000000A002-20261112T000000Z-auto.csv",
                      b"carrier,freq_mhz,s0,s1,s2,s3,s4,s5,bits_mean\n1,nan,0,0,0,0,0,0,0\n")]),
    "bad timestamp": make([("data/captures/02000000A001_02000000A002-20261399T000000Z-auto.csv", good_csv)]),
    "chart without day": make([("data/analysis/2026-11-12/x.png", b"\x89PNG\r\n\x1a\n")]),
    "chart not png": make([("data/analysis/2026-11-12.json", json.dumps({"date": "2026-11-12", "links": []}).encode()),
                           ("data/analysis/2026-11-12/x.png", b"<svg/>")]),
    "analysis wrong date": make([("data/analysis/2026-11-12.json", json.dumps({"date": "2026-11-13"}).encode())]),
    "analysis bad date": make([("data/analysis/2026-13-45.json", json.dumps({"date": "2026-13-45"}).encode())]),
    "setting out of range": make([("config/settings.json", json.dumps({"capture_keep": 10 ** 9}).encode())]),
    "alias bad key": make([("config/aliases.json", json.dumps({"../x": "y"}).encode())]),
    "alias control chars": make([("config/aliases.json", json.dumps({PEER: "a\x1bb"}).encode())]),
    "zip bomb": make([("data/captures/02000000A001_02000000A002-20261112T000000Z-auto.csv", b"0" * 3_000_000)]),
    "duplicate name": None,
    "no manifest": None,
}
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as zz:
    zz.writestr("config/aliases.json", b"{}")
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        zz.writestr("config/aliases.json", b"{}")
    zz.writestr("manifest.json", b"{}")
cases["duplicate name"] = buf.getvalue()
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as zz:
    zz.writestr("config/aliases.json", b"{}")
cases["no manifest"] = buf.getvalue()

before = sorted(os.listdir(DA)) + sorted(os.listdir(os.path.join(DA, "captures")))
for name, blob in cases.items():
    s, _, d = req(A, "POST", "/api/import?scope=all", blob, {**TOK, "Content-Type": "application/zip"})
    check(f"malicious bundle refused: {name}", s == 400, f"{s} {d[:200]}")
after = sorted(os.listdir(DA)) + sorted(os.listdir(os.path.join(DA, "captures")))
check("nothing changed by refused bundles", before == after and not glob.glob(os.path.join(DA, ".import", "*")),
      set(after) ^ set(before))
check("nothing written outside the data dir", not os.path.exists(os.path.join(T, "evil.csv"))
      and not os.path.exists("/evil.csv"))

# ---- CLI -------------------------------------------------------------------------------------
DC = os.path.join(T, "C")
shutil.rmtree(DC, ignore_errors=True)
os.makedirs(DC)
env = dict(os.environ, PLC_DATA_DIR=DC)
cli = [sys.executable, os.path.join(ROOT, "collector", "bundle.py")]
r = subprocess.run(cli + ["import", os.path.join(T, "b-export.zip"), "--dry-run"], env=env,
                   capture_output=True, text=True)
check("CLI dry run", r.returncode == 0 and "Dry run" in r.stdout and not os.listdir(os.path.join(DC, ".import")),
      r.stdout + r.stderr)
r = subprocess.run(cli + ["import", os.path.join(T, "b-export.zip")], env=env, capture_output=True, text=True,
                   stdin=subprocess.DEVNULL)
check("CLI import into an empty dir (no conflicts) works without a terminal", r.returncode == 0, r.stdout + r.stderr)
print(r.stdout)
open(os.path.join(DC, "labels.json"), "w").write(json.dumps({PEER: [{"from": None, "label": "other"}]}))
r = subprocess.run(cli + ["import", os.path.join(T, "b-export.zip")], env=env, capture_output=True, text=True,
                   stdin=subprocess.DEVNULL)
check("CLI with conflicts and no terminal exits 2", r.returncode == 2 and "--on-conflict" in r.stderr, r.stderr)
r = subprocess.run(cli + ["import", os.path.join(T, "b-export.zip"), "--on-conflict", "existing"], env=env,
                   capture_output=True, text=True)
check("CLI --on-conflict existing", r.returncode == 0
      and json.load(open(os.path.join(DC, "labels.json")))[PEER][-1]["label"] == "other",
      r.stdout + r.stderr)
r = subprocess.run(cli + ["export", "--scope", "data", "-o", os.path.join(T, "c-data.zip")], env=env,
                   capture_output=True, text=True)
zc = zipfile.ZipFile(os.path.join(T, "c-data.zip"))
check("CLI export data-only", r.returncode == 0 and not any(n.startswith("config/") for n in zc.namelist()),
      r.stdout + r.stderr)
r = subprocess.run(cli + ["import", "/etc/passwd"], env=env, capture_output=True, text=True)
check("CLI refuses a non-bundle", r.returncode == 1 and "Refused" in r.stderr, r.stderr)
print("FAILS:", fails)
sys.exit(1 if fails else 0)
