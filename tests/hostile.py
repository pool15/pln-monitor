"""Hostile-input checks against the two test servers (A: PLC_UI_TOKEN set, B: no token).

Run by tests/run.sh, which starts the servers and sets PLN_TEST_DIR and the ports."""
import http.client
import json
import os
import sys
import urllib.parse

T = os.environ["PLN_TEST_DIR"]
A, B = int(os.environ["PLN_TEST_PORT_A"]), int(os.environ["PLN_TEST_PORT_B"])
LOCAL, PEER = "02:00:00:00:A0:01", "02:00:00:00:A0:02"
fails = 0


def req(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    h = {"Host": f"127.0.0.1:{port}"}
    h.update(headers or {})
    c.request(method, path, body=body, headers=h)
    r = c.getresponse()
    data = r.read()
    return r.status, dict(r.getheaders()), data


def check(name, cond, extra=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))
    if not cond:
        fails += 1


UI = {"X-PLN-Request": "1"}
TOK = {"X-PLN-Request": "1", "X-PLN-Token": "s3cret"}

# --- CSRF / auth -------------------------------------------------------------
s, _, d = req(B, "POST", "/api/settings", b'{"capture_keep":"10"}', {"Content-Type": "application/json"})
check("POST without X-PLN-Request refused", s == 403, s)
s, _, d = req(B, "POST", "/api/settings", b'{"capture_keep":"10"}',
              {**UI, "Origin": "http://evil.example", "Content-Type": "application/json"})
check("cross-origin POST refused", s == 403, s)
s, _, d = req(B, "POST", "/api/settings", b'{"capture_keep":"10"}', {**UI, "Origin": "null"})
check("Origin null refused", s == 403, s)
s, _, d = req(B, "POST", "/api/settings", b'{"capture_keep":"280"}',
              {**UI, "Origin": f"http://127.0.0.1:{B}"})
check("same-origin POST accepted (no token server)", s == 200 and json.loads(d)["ok"], d[:200])
s, _, d = req(A, "POST", "/api/settings", b'{"capture_keep":"280"}', UI)
check("token server: POST without token -> 401", s == 401, s)
s, _, d = req(A, "POST", "/api/settings", b'{"capture_keep":"280"}', {**UI, "X-PLN-Token": "wrong"})
check("token server: wrong token -> 401", s == 401, s)
s, _, d = req(A, "POST", "/api/settings", b'{"capture_keep":"280"}', TOK)
check("token server: right token accepted", s == 200 and json.loads(d)["ok"], d[:200])
s, _, d = req(A, "GET", "/api/settings")
check("token value never served", b"s3cret" not in d and b'"set"' in d)

# --- body limits ---------------------------------------------------------------
s, _, d = req(B, "POST", "/api/settings", b"{" + b" " * 70000 + b"}", UI)
check("oversized JSON body -> 413", s == 413, s)
s, _, d = req(B, "POST", "/api/aliases", b"[1,2]", UI)
check("non-object JSON -> 400", s == 400, s)

# --- settings bounds -----------------------------------------------------------
for k, v in [("capture_keep", "100001"), ("spectral_interval", "999999999"), ("capture_max_age_h", "nan"),
             ("capture_max_age_h", "1e309"), ("analysis_keep", "-1")]:
    s, _, d = req(B, "POST", "/api/settings", json.dumps({k: v}).encode(), UI)
    check(f"setting {k}={v} rejected", s == 200 and not json.loads(d)["ok"], d[:150])

# --- MAC validation: paths and command lines ------------------------------------
bad = ["../../etc", "*", "AA:BB", "-oProxyCommand=x", "02:00:00:00:A0:01/..", "02000000A001", "02:00:00:00:A0:01\n"]
for m in bad:
    for path in ("/api/captures", "/api/download", "/plot.png"):
        qs = f"?anchor={urllib.parse.quote(m)}&peer={PEER}"
        s, _, d = req(B, "GET", path + qs)
        check(f"GET {path} anchor={m!r} -> 400", s == 400, s)
    for path in ("/api/delete", "/api/retire", "/api/capture"):
        qs = f"?anchor={LOCAL}&peer={urllib.parse.quote(m)}&keep=0"
        s, _, d = req(B, "POST", path + qs, None, UI)
        check(f"POST {path} peer={m!r} -> 400", s == 400, s)
    s, _, d = req(B, "GET", "/api/state?anchor=" + urllib.parse.quote(m))
    check(f"/api/state anchor={m!r} falls back to local", s == 200 and json.loads(d)["anchor"] == LOCAL, d[:100])
s, _, d = req(B, "POST", "/api/aliases", json.dumps({"../x": "a"}).encode(), UI)
check("alias with non-MAC key -> 400", s == 400, s)
s, _, d = req(B, "POST", "/api/aliases", json.dumps({PEER.lower(): "bravo\x00\x1b[31m" + "x" * 100}).encode(), UI)
al = json.loads(d).get("aliases", {})
check("alias cleaned (control chars removed, 60 max)", s == 200 and al.get(PEER, "").startswith("bravo[31m")
      and len(al[PEER]) <= 60, al)
s, _, d = req(B, "POST", f"/api/capture?anchor={LOCAL}&peer=AA:BB:CC:DD:EE:FF", None, UI)
check("capture to an adapter not on the network refused", s == 200 and not json.loads(d)["ok"], d[:150])
s, _, d = req(B, "POST", f"/api/capture?anchor={LOCAL}&peer={PEER}", None, UI)
check("capture to a real adapter works", s == 200 and json.loads(d)["ok"], d[:150])
log = open(os.path.join(T, "argv.log")).read()
check("no hostile value reached a command line", not any(x in log for x in ("etc", "Proxy", "*", "EE:FF")), log[-300:])

# --- analysis routes -------------------------------------------------------------
s, _, d = req(B, "GET", "/api/analysis/chart?date=../../..&name=x.png")
check("chart traversal -> 404", s == 404, s)
s, _, d = req(B, "GET", "/api/analysis/chart?date=2026-11-12&name=..%2F..%2Fsettings.json")
check("chart name traversal -> 404", s == 404, s)
s, h, d = req(B, "GET", '/api/analysis/download?date=2026-11-12"%0d%0aX:y')
check("analysis download with junk date -> 404", s == 404, s)

# --- headers ---------------------------------------------------------------------
s, h, d = req(B, "GET", "/")
csp = h.get("Content-Security-Policy", "")
check("CSP on the page, no unsafe-inline scripts", "script-src 'sha256-" in csp and "unsafe-inline' ;" not in csp
      and "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0], csp)
check("nosniff header", h.get("X-Content-Type-Options") == "nosniff")
check("no inline event handlers left", b' onerror="' not in d and b" onclick=\"" not in d)

# --- import gating ---------------------------------------------------------------
s, _, d = req(B, "POST", "/api/import?scope=all", b"PK", {**UI, "Content-Type": "application/zip"})
check("import refused without PLC_UI_TOKEN", s == 403, s)
s, _, d = req(B, "GET", "/api/auth")
check("auth says import unavailable without token", json.loads(d) == {"token_required": False,
      "import_available": False, "import_max_mb": 512}, d)
s, _, d = req(A, "POST", "/api/import?scope=all", b"PK", {**UI, "Content-Type": "application/zip"})
check("import needs the token on the token server", s == 401, s)
# A refused upload must get its reply, not a reset connection: the server reads and
# drops refused bodies up to 16 MiB. 8 MiB is more than loopback's socket buffers
# hold, so without that the client sees a broken pipe instead of the 401.
BIG = b"PK" + os.urandom(8 * 1024 ** 2 - 2)
for label, hdr in (("no token", UI), ("wrong token", {**UI, "X-PLN-Token": "wrong"})):
    try:
        s, _, d = req(A, "POST", "/api/import?scope=all", BIG, {**hdr, "Content-Type": "application/zip"})
        ok = s == 401 and b"access token" in d
    except OSError as e:
        s, ok = f"{e.__class__.__name__}: {e}", False
    check(f"8 MiB upload with {label}: clean 401 reply", ok, s)
s, _, d = req(A, "POST", "/api/auth/check", b"{}", {**UI, "Content-Type": "application/json"})
check("token check without token -> 401", s == 401, s)
s, _, d = req(A, "POST", "/api/auth/check", b"{}", {**UI, "X-PLN-Token": "wrong", "Content-Type": "application/json"})
check("token check with wrong token -> 401", s == 401, s)
s, _, d = req(A, "POST", "/api/auth/check", b"{}", {**TOK, "Content-Type": "application/json"})
check("token check with right token -> ok", s == 200 and json.loads(d) == {"ok": True}, d[:200])
s, _, d = req(B, "POST", "/api/auth/check", b"{}", {**UI, "Content-Type": "application/json"})
check("token check on a server without a token -> ok", s == 200 and json.loads(d) == {"ok": True}, d[:200])
s, _, d = req(A, "POST", "/api/import?scope=all", b"not a zip", {**TOK, "Content-Type": "application/zip"})
check("import of a non-zip refused cleanly", s == 400 and b"not a zip" in d, d[:200])
s, _, d = req(A, "POST", "/api/import?scope=all", None,
              {**TOK, "Content-Type": "application/zip", "Content-Length": str(600 * 1024 * 1024)})
check("oversized upload refused before reading", s == 413, s)
print("FAILS:", fails)
sys.exit(1 if fails else 0)
