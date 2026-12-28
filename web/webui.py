#!/usr/bin/env python3
"""pln-monitor web UI: on-demand spectral views, served in the collector process.

Started by collector.serve() via start(port, backend), where `backend` is the live
collector module (discovery, device access, labels and the stored-CSV layout are
shared, not re-imported). Plot rendering uses plot_tonemap (matplotlib).

Every tone map is captured from an *anchor* adapter's perspective toward a *peer*
(plctone addressed to the anchor, far end = peer). The anchor defaults to the local
adapter; a remote anchor is relayed over the powerline.

The page itself is web/index.html: one page with six tabs (View, Files, Configure,
Status, About, Reference) switched client-side by the URL fragment (#view, #files, ...).

Routes:
  GET  /                           the page (web/index.html)
  GET  /api/state?anchor=          adapters, per-link summary, all capture sets
  GET  /api/map?mesh=0|1           network map: adapters present and past, links and PHY rates
  GET  /api/status                 host/runtime state (Status tab, header badges)
  GET  /api/settings               runtime settings (all editable) + deployment settings
  POST /api/settings               JSON {key: value, ...}; validated, saved, applied live; null resets
  GET  /api/profile                the active regulatory profile + the list of profiles (About)
  GET  /api/analysis?date=         a daily analysis result (default newest) + dates + run status
  GET  /api/analyses               every stored daily analysis, with sizes (Files)
  GET  /api/analysis/download?date=   one day's analysis as a zip (JSON + charts)
  POST /api/analysis/delete?date=  delete one day's analysis
  POST /api/analysis/retire?keep=N keep the newest N analyses
  POST /api/aliases                JSON {mac: alias, ...}; the adapters' labels; empty
                                   clears. Applies from now on (a first label: to
                                   everything recorded)
  POST /api/labels                 JSON {changes: [{do, mac, ...}], preview}; labels with the
                                   time they apply from (see collector.change_labels)
  POST /api/analysis/run           start an analysis run now (background)
  GET  /api/analysis/chart?date=&name=   a per-link chart from an analysis run
  GET  /api/example.png            annotated spectrum example (About)
  GET  /api/captures?anchor=&peer= stored captures for a link: file names and how to list them
  GET  /api/download?anchor=&peer= a link's capture set as a zip of CSVs
  POST /api/capture?anchor=&peer=  fresh (manual) tone-map capture for a link
  POST /api/alias?mac=&alias=      the same for one adapter
  POST /api/retire?anchor=&peer=&keep=N|&days=D   prune a link's captures
  POST /api/delete?anchor=&peer=   delete a link's whole capture set
  GET  /plot.png?anchor=&peer=&mode=&span=&plain=&compare=
        render spectrum|waterfall. span: seconds of history (0 = all, -1 = newest
        capture only); plain=1: spectrum without annotations; compare=<capture
        filename of the same pair>: draw that capture over the spectrum

  GET  /api/auth                   whether changes need the token; whether UI import is available
  POST /api/auth/check             JSON {}: succeeds only if the request passes the POST checks
                                   (the UI's token check before an upload)
  GET  /api/export?scope=config|data|all   the export bundle (zip)
  POST /api/import?scope=          body = a bundle (zip): validate, stage, return the plan
  POST /api/import/apply           JSON {id, choices: {item: "imported"|"existing"}}
  POST /api/import/cancel          JSON {id}

Every POST must carry the header `X-PLN-Request: 1` (a cross-site page can't send it
without a CORS preflight, which this server never grants) and, when the browser
sends one, an Origin matching the Host. When PLC_UI_TOKEN is set, every POST must
also carry it as `X-PLN-Token`; import is only offered when it is set. A refused
POST's body is read and dropped (up to DISCARD_MAX) so the refusal reaches the
client instead of a reset connection. MACs in
requests are validated before they reach a path or a command line. Nothing here
writes to an adapter.
"""
from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import hmac
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_HERE = os.path.dirname(os.path.abspath(__file__))  # the web/ dir
_ROOT = os.path.dirname(_HERE)                       # repo root (holds samples/)
sys.path.insert(0, _HERE)                            # web/ -> plot_tonemap
import plot_tonemap as pt  # noqa: E402
import bundle              # noqa: E402  (collector/, on sys.path via the collector)

_backend = None  # the collector module, set by start()
_heavy = threading.BoundedSemaphore(2)   # concurrent plot renders / zip builds
JSON_MAX = 64 * 1024                     # largest JSON body accepted
DISCARD_MAX = 16 * 1024 ** 2             # largest refused body read (and dropped) so the reply gets through
_example_cache: dict = {}  # profile key -> rendered example spectrum PNG (bytes), b"" if unavailable

_INDEX_FILE = os.path.join(_HERE, "index.html")   # the single-page UI


def _index_html() -> tuple[bytes, str]:
    """The page and its Content-Security-Policy. The page's one inline script is
    allowed by its hash, so no other script can run in it."""
    with open(_INDEX_FILE, "rb") as fh:          # read per request: cheap, and edits need no restart
        html = fh.read()
    hashes = []
    for m in re.finditer(rb"<script>(.*?)</script>", html, re.S):
        hashes.append("'sha256-" + base64.b64encode(hashlib.sha256(m.group(1)).digest()).decode() + "'")
    csp = ("default-src 'none'; script-src " + (" ".join(hashes) or "'none'") +
           "; style-src 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self'; "
           "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    return html, csp


def _parse_ts(path: str):
    m = re.search(r"-(\d{8}T\d{6}Z)(?:-\w+)?\.csv$", os.path.basename(path))
    return _dt.datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=_dt.timezone.utc) if m else None


def _human(td: _dt.timedelta) -> str:
    s = int(td.total_seconds())
    if s < 90:
        return f"{s}s"
    if s < 5400:
        return f"{s // 60}m"
    if s < 172800:
        h, m = divmod(s // 60, 60)
        return f"{h}h{m}m" if m else f"{h}h"
    return f"{s // 86400}d"


def _waterfall_labels(files: list[str]) -> list[str]:
    """Newest capture gets an absolute stamp (display zone); the rest show their age relative
    to it (e.g. -5m, -1h20m, -2d)."""
    times = [_parse_ts(f) for f in files]
    newest = max((t for t in times if t), default=None)
    out = []
    for t in times:
        if t is None:
            out.append("?")
        elif t == newest:
            out.append(_backend.fmt_time(t, "%d %b %H:%M %Z"))
        else:
            out.append("-" + _human(newest - t))
    return out


def _name(mac: str, t=None) -> str:
    """The adapter as it was labelled at `t` (default: now)."""
    alias = _backend.labels.label_at(_backend.load_labels(), mac.upper(), t)
    return f"{alias} ({mac})" if alias else mac


def _dated_label(path: str) -> str:
    """_cap_label, with the adapters' labels where they differ from those of the newest capture."""
    p, t = _backend._parse_capture_name(path), _parse_ts(path)
    if not (p and t):
        return _cap_label(path)
    newest = _parse_ts(_backend.list_captures(p["anchor"], p["peer"])[-1])
    hist, at = _backend.load_labels(), _backend.labels.label_at
    then = [at(hist, m, t) or m for m in (p["anchor"], p["peer"])]
    now = [at(hist, m, newest) or m for m in (p["anchor"], p["peer"])]
    return _cap_label(path) + (f" · {then[0]} → {then[1]}" if then != now else "")


def _window_and_sample(files: list[str], span: int, maxn: int = 30) -> list[str]:
    """Captures within the last `span` seconds (span=0 -> all), downsampled to at
    most `maxn` evenly-spaced captures (always keeping the oldest and newest in window)."""
    if span > 0:
        cutoff = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(seconds=span)
        files = [f for f in files if (_parse_ts(f) and _parse_ts(f) >= cutoff)]
    if len(files) > maxn:
        idx = sorted({round(i * (len(files) - 1) / (maxn - 1)) for i in range(maxn)})
        files = [files[j] for j in idx]
    return files


def _cap_label(path: str) -> str:
    t = _parse_ts(path)
    m = re.search(r"-(auto|manual)\.csv$", os.path.basename(path))
    return (_backend.fmt_time(t, "%d %b %H:%M %Z") if t else os.path.basename(path)) + (f" ({m.group(1)})" if m else "")


def _example_png() -> bytes | None:
    """Render (once, then cache) an annotated spectrum from a bundled sample
    tone map, for the About section. Returns None if no sample ships with the build."""
    prof = _backend.REG_PROFILE
    if prof.key in _example_cache:
        return _example_cache[prof.key] or None
    import glob
    samples = sorted(glob.glob(os.path.join(_ROOT, "samples", "tonemap-*.txt")))
    if not samples:
        _example_cache[prof.key] = b""  # tried, nothing to render -> About hides the <img>
        return None
    try:
        with open(samples[0], encoding="utf-8") as fh:
            cap = _backend.plctone_parse.parse(fh.read())
        freq = [c["freq_mhz"] for c in cap["carriers"]]
        bits = [c["bits_mean"] for c in cap["carriers"]]
        tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        tmp.close()
        try:
            pt.spectrum([(freq, bits)], tmp.name, "example link — spectrum", ["example capture"],
                        profile=prof)
            with open(tmp.name, "rb") as fh:
                _example_cache[prof.key] = fh.read()
        finally:
            try:
                os.remove(tmp.name)
            except OSError:
                pass
    except Exception:
        _example_cache[prof.key] = b""
    return _example_cache[prof.key] or None


def render_plot(anchor: str, peer: str, mode: str, span: int, plain: bool = False,
                compare: str | None = None) -> bytes | None:
    if mode not in pt.MODES:
        mode = "spectrum"              # anything unknown falls back to the default view
    caps = _backend.list_captures(anchor, peer)
    if not caps:                       # nothing stored -> capture on demand
        ok = _backend.capture_tonemap(anchor, peer).get("ok")
        _backend.log(f"graph request: captured {_backend._link(anchor, peer)} on demand (none stored): "
                     + ("ok" if ok else "failed"))
        if not ok:
            return None
        caps = _backend.list_captures(anchor, peer)
    newest = _parse_ts(caps[-1])
    title = f"{_name(anchor, newest)} → {_name(peer, newest)} — {mode}"
    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    tmp.close()
    try:
        if mode == "spectrum":
            files = [caps[-1]] if span < 0 else (_window_and_sample(caps, span, pt.MAX_RANGE_CAPTURES)
                                                 or [caps[-1]])
            if files[-1] != caps[-1]:
                files.append(caps[-1])     # the spectrum always centres on the newest capture
            labels = [""] * (len(files) - 1) + ["newest " + _cap_label(files[-1])]
            cmp_ = None
            if compare:
                match = [f for f in caps if os.path.basename(f) == os.path.basename(compare)]
                if match:
                    cf, cb = pt.load(match[0])
                    cmp_ = (cf, cb, _dated_label(match[0]))
            pt.spectrum([pt.load(f) for f in files], tmp.name, title, labels,
                        profile=_backend.REG_PROFILE, annotate=not plain, compare=cmp_)
        else:
            files = _window_and_sample(caps, span if span > 0 else 0)
            if not files:
                return None
            pt.waterfall([pt.load(f) for f in files], tmp.name, title, _waterfall_labels(files),
                         profile=_backend.REG_PROFILE)
        with open(tmp.name, "rb") as fh:
            return fh.read()
    finally:
        try:
            os.remove(tmp.name)
        except OSError:
            pass


class WebHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code: int, body, ctype: str, headers: dict | None = None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if ctype.startswith(("text/html", "application/json")):
                self.send_header("Cache-Control", "no-store")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # client cancelled/navigated (e.g. a superseded plot request) -- benign

    def _route(self):
        u = urllib.parse.urlparse(self.path)
        return u.path.rstrip("/") or "/", urllib.parse.parse_qs(u.query)

    @property
    def via(self) -> str:
        """Who made a change, for the log: the UI and the client's address."""
        return f"UI {self.client_address[0]}"

    def _json_err(self, code: int, msg: str):
        return self._send(code, json.dumps({"ok": False, "error": msg, "errors": [msg]}), "application/json")

    def _pair(self, q):
        """(anchor, peer) as canonical MACs, or None (after sending 400)."""
        a = _backend.valid_mac(q.get("anchor", [""])[0])
        p = _backend.valid_mac(q.get("peer", [""])[0])
        if not (a and p):
            self._json_err(400, "anchor and peer must be MAC addresses (AA:BB:CC:DD:EE:FF)")
            return None
        return a, p

    def _discard_body(self):
        """Read and drop the body of a request that is being refused unread.

        Closing the connection while the client is still sending makes it see a reset
        instead of the reply (a browser reports only "connection closed"). Bodies up
        to DISCARD_MAX are read so the reply arrives cleanly; a larger one isn't read
        for an unauthorised client, so the reply may not reach it. The UI avoids that
        case by checking its token (/api/auth/check) before it uploads a bundle."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > DISCARD_MAX:
            self.close_connection = True
            return
        while n > 0:
            chunk = self.rfile.read(min(n, 65536))
            if not chunk:
                break
            n -= len(chunk)

    def _refuse(self, code: int, msg: str) -> bool:
        self._discard_body()
        self._json_err(code, msg)
        return False

    def _authorised(self) -> bool:
        """Checks every POST must pass; sends the error and returns False if not."""
        if self.headers.get("X-PLN-Request") != "1":
            return self._refuse(403, "missing X-PLN-Request header")
        origin = self.headers.get("Origin")
        if origin and origin != "null":
            if urllib.parse.urlparse(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
                return self._refuse(403, "cross-origin request refused")
        elif origin == "null":
            return self._refuse(403, "cross-origin request refused")
        token = _backend.UI_TOKEN
        if token and not hmac.compare_digest(self.headers.get("X-PLN-Token", "").encode(), token.encode()):
            return self._refuse(401, "this server needs its access token for changes")
        return True

    def _read_json(self):
        """The request's JSON object body (<= JSON_MAX bytes), or None after sending 400/413."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0:
            self._json_err(400, "bad Content-Length")
            return None
        if n > JSON_MAX:
            self._json_err(413, f"request body too large (max {JSON_MAX} bytes)")
            return None
        try:
            obj = json.loads(self.rfile.read(n) or b"{}") if n else {}
            if not isinstance(obj, dict):
                raise ValueError("expected a JSON object")
        except (ValueError, UnicodeDecodeError) as e:
            self._json_err(400, f"bad request: {e}")
            return None
        return obj

    def _heavy_or_busy(self) -> bool:
        if _heavy.acquire(timeout=30):
            return True
        self._send(503, "busy, try again shortly", "text/plain", {"Retry-After": "5"})
        return False

    def do_GET(self):
        path, q = self._route()
        if path == "/":
            html, csp = _index_html()
            return self._send(200, html, "text/html; charset=utf-8", {"Content-Security-Policy": csp})
        if path == "/api/auth":
            return self._send(200, json.dumps({"token_required": bool(_backend.UI_TOKEN),
                                               "import_available": bool(_backend.UI_TOKEN),
                                               "import_max_mb": _backend.IMPORT_MAX_MB}),
                              "application/json")
        if path == "/api/settings":
            return self._send(200, json.dumps(_backend.settings_state()), "application/json")
        if path == "/api/profile":
            _d, profs = _backend.regprofile.load_all()
            return self._send(200, json.dumps({
                "active": _backend.REG_PROFILE.as_dict(),
                "profiles": [{"key": p.key, "name": p.name} for p in profs.values()]}),
                "application/json")
        if path == "/api/analysis":
            daily = sys.modules.get("daily")
            if daily is None or daily._backend is None:
                return self._send(200, json.dumps({"available": False,
                                                   "reason": "analysis module not loaded (see collector log)"}),
                                  "application/json")
            return self._send(200, json.dumps({"available": True, **daily.latest(q.get("date", [None])[0])}),
                              "application/json")
        if path == "/api/analyses":
            daily = sys.modules.get("daily")
            if daily is None or daily._backend is None:
                return self._send(200, json.dumps({"available": False, "analyses": []}), "application/json")
            return self._send(200, json.dumps({"available": True, "analyses": daily.history(daily.out_dir(), daily._tz()),
                                               "keep": _backend.ANALYSIS_KEEP}), "application/json")
        if path == "/api/analysis/download":
            daily = sys.modules.get("daily")
            date = q.get("date", [""])[0]
            data = daily.zip_result(daily.out_dir(), date) if daily and daily._backend and daily._valid_date(date) else None
            if not data:
                return self._send(404, "no analysis for that date", "text/plain")
            return self._send(200, data, "application/zip",
                              {"Content-Disposition": f'attachment; filename="pln-analysis-{date}.zip"'})
        if path == "/api/analysis/chart":
            daily = sys.modules.get("daily")
            p = (daily.chart_path(q.get("date", [""])[0], q.get("name", [""])[0])
                 if daily and daily._backend else None)
            if not p:
                return self._send(404, "no chart", "text/plain")
            with open(p, "rb") as fh:
                return self._send(200, fh.read(), "image/png")
        if path == "/api/download":
            pair = self._pair(q)
            if not pair:
                return
            anchor, peer = pair
            caps = _backend.list_captures(anchor, peer)
            if not caps:
                return self._send(404, "no captures for that link", "text/plain")
            if not self._heavy_or_busy():
                return
            try:
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                    for f in caps:
                        try:
                            z.write(f, os.path.basename(f))
                        except OSError:
                            pass          # removed by housekeeping meanwhile
            finally:
                _heavy.release()
            name = f"{_backend._pair_slug(anchor, peer)}-captures.zip"
            return self._send(200, buf.getvalue(), "application/zip",
                              {"Content-Disposition": f'attachment; filename="{name}"'})
        if path == "/api/export":
            scope = q.get("scope", ["all"])[0]
            if scope not in bundle.SCOPES:
                return self._json_err(400, "scope must be config, data or all")
            if not self._heavy_or_busy():
                return
            tmpdir = os.path.join(_backend.DATA_DIR, ".export")
            os.makedirs(tmpdir, exist_ok=True)
            out = os.path.join(tmpdir, os.urandom(8).hex() + ".zip")
            try:
                man = bundle.export(out, scope)
                size = os.path.getsize(out)
                c = man["counts"]
                _backend.log(f"{self.via}: exported a bundle ({scope}): {c['captures']} captures, "
                             f"{c['analyses']} analyses, {size // 1024} KB")
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(size))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Disposition", f'attachment; filename="{bundle.default_name()}"')
                self.end_headers()
                with open(out, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                return self._send(500, f"export failed: {e.__class__.__name__}", "text/plain")
            finally:
                _heavy.release()
                _backend.release_memory()
                try:
                    os.remove(out)
                except OSError:
                    pass
            return
        if path == "/api/map":
            return self._send(200, json.dumps(_backend.map_state(q.get("mesh", ["0"])[0] == "1")),
                              "application/json")
        if path == "/api/state":
            return self._send(200, json.dumps(_backend.ui_state(q.get("anchor", [None])[0])),
                              "application/json")
        if path == "/api/status":
            return self._send(200, json.dumps(_backend.server_status()), "application/json")
        if path == "/api/example.png":
            try:
                data = _example_png()
            except Exception as e:
                return self._send(500, f"example error: {e}", "text/plain")
            if not data:
                return self._send(404, "no sample", "text/plain")
            return self._send(200, data, "image/png")
        if path == "/api/captures":
            pair = self._pair(q)
            if not pair:
                return
            anchor, peer = pair
            caps = _backend.list_captures(anchor, peer)
            return self._send(200, json.dumps({"anchor": anchor, "peer": peer,
                                               "captures": [os.path.basename(f) for f in caps],
                                               "labels": [_dated_label(f) for f in caps]}),
                              "application/json")
        if path == "/plot.png":
            pair = self._pair(q)
            if not pair:
                return
            anchor, peer = pair
            mode = q.get("mode", ["spectrum"])[0]
            try:
                span = int(q.get("span", ["21600"])[0] or 21600)
            except ValueError:
                span = 21600
            span = max(-1, min(span, 10 * 365 * 86400))
            if not self._heavy_or_busy():
                return
            try:
                data = render_plot(anchor, peer, mode, span,
                                   plain=q.get("plain", ["0"])[0] == "1",
                                   compare=q.get("compare", [None])[0])
            except Exception as e:
                return self._send(500, f"plot error: {e.__class__.__name__}", "text/plain")
            finally:
                _heavy.release()
                _backend.release_memory()
            if not data:
                return self._send(404, "no data", "text/plain")
            return self._send(200, data, "image/png")
        self._send(404, "not found", "text/plain")

    def do_POST(self):
        path, q = self._route()
        if not self._authorised():
            return
        if path == "/api/auth/check":           # lets the UI confirm its token before a large upload
            if self._read_json() is None:
                return
            return self._send(200, json.dumps({"ok": True}), "application/json")
        if path == "/api/settings":
            changes = self._read_json()
            if changes is None:
                return
            return self._send(200, json.dumps(_backend.update_settings(changes, self.via)), "application/json")
        if path.startswith("/api/import"):
            return self._import(path, q)
        if path in ("/api/analysis/delete", "/api/analysis/retire"):
            daily = sys.modules.get("daily")
            if daily is None or daily._backend is None:
                return self._send(200, json.dumps({"ok": False, "error": "analysis module not loaded"}),
                                  "application/json")
            if path.endswith("delete"):
                date = q.get("date", [""])[0]
                ok = daily.delete_result(daily.out_dir(), date)
                if ok:
                    _backend.log(f"{self.via}: deleted the daily analysis of {date}")
                return self._send(200, json.dumps({"ok": ok, "removed": int(ok)}), "application/json")
            try:
                keep = int(q.get("keep", [""])[0])
            except ValueError:
                return self._send(400, "keep must be a whole number", "text/plain")
            removed = daily.retire_results(daily.out_dir(), max(keep, 1), via=self.via)   # never empties
            return self._send(200, json.dumps({"ok": True, "removed": removed}), "application/json")
        if path == "/api/aliases":
            changes = self._read_json()
            if changes is None:
                return
            try:
                before = _backend.load_aliases()
                aliases = _backend.save_aliases(changes)
            except ValueError as e:
                return self._json_err(400, str(e))
            diff = [f"{m} = {aliases[m]!r}" if m in aliases else f"{m} cleared"
                    for m in sorted(set(before) | set(aliases)) if before.get(m) != aliases.get(m)]
            if diff:
                _backend.log(f"{self.via}: adapter labels: {'; '.join(diff)}")
            return self._send(200, json.dumps({"ok": True, "aliases": aliases}), "application/json")
        if path == "/api/labels":               # labels with their times, and corrections
            body = self._read_json()
            if body is None:
                return
            preview = body.get("preview") is True
            try:
                effect = _backend.change_labels(body.get("changes"), preview)
            except ValueError as e:
                return self._json_err(400, str(e))
            if not preview:
                _backend.log(f"{self.via}: adapter labels: "
                             + "; ".join(f"{c.get('do')} {_backend.valid_mac(c.get('mac'))}"
                                         + (f" {_backend.clean_alias(c['label'])!r}" if "label" in c else "")
                                         + (f" at {str(c['at'])[:16]}" if c.get("at") else "")
                                         for c in body["changes"]))
            return self._send(200, json.dumps({"ok": True, "effect": effect}), "application/json")
        if path == "/api/analysis/run":
            daily = sys.modules.get("daily")
            if daily is None or daily._backend is None:
                return self._send(200, json.dumps({"ok": False, "error": "analysis module not loaded"}),
                                  "application/json")
            started = daily.run_async("manual")
            if started:
                _backend.log(f"{self.via}: started a daily analysis run")
            return self._send(200, json.dumps({"ok": started}), "application/json")
        if path == "/api/delete":
            pair = self._pair(q)
            if not pair:
                return
            anchor, peer = pair
            return self._send(200, json.dumps(_backend.retire_captures(anchor, peer, keep=0, via=self.via)),
                              "application/json")
        if path == "/api/capture":
            pair = self._pair(q)
            if not pair:
                return
            anchor, peer = pair
            try:
                res = _backend.capture_tonemap(anchor, peer, origin="manual")
            except Exception as e:
                res = {"ok": False, "anchor": anchor, "peer": peer, "error": e.__class__.__name__}
            _backend.log(f"{self.via}: manual capture of {_backend._link(anchor, peer)}: "
                         + ("ok" if res.get("ok") else f"failed ({res.get('error') or 'no result'})"))
            return self._send(200, json.dumps(res), "application/json")
        if path == "/api/alias":
            mac = _backend.valid_mac(q.get("mac", [""])[0])
            if not mac:
                return self._json_err(400, "mac must be a MAC address")
            alias = _backend.clean_alias(q.get("alias", [""])[0])
            try:
                _backend.save_aliases({mac: alias})
            except ValueError as e:
                return self._json_err(400, str(e))
            _backend.log(f"{self.via}: adapter labels: {mac} = {alias!r}" if alias else f"{self.via}: adapter labels: {mac} cleared")
            return self._send(200, json.dumps({"ok": True, "mac": mac, "alias": alias}),
                              "application/json")
        if path == "/api/retire":
            pair = self._pair(q)
            if not pair:
                return
            anchor, peer = pair
            keep = q.get("keep", [None])[0]
            days = q.get("days", [None])[0]
            try:
                res = _backend.retire_captures(
                    anchor, peer,
                    keep=int(keep) if keep not in (None, "") else None,
                    days=float(days) if days not in (None, "") else None, via=self.via)
            except (ValueError, TypeError, OverflowError) as e:
                res = {"ok": False, "error": str(e)}
            return self._send(200, json.dumps(res), "application/json")
        self._send(404, "not found", "text/plain")


    def _import(self, path, q):
        """Import from the UI: only when PLC_UI_TOKEN is set (and _authorised checked it)."""
        if not _backend.UI_TOKEN:
            return self._json_err(403, "Import from the web UI needs PLC_UI_TOKEN to be set on the server. "
                                       "The command-line import (collector/bundle.py) is always available.")
        try:
            if path == "/api/import":
                scope = q.get("scope", ["all"])[0]
                if scope not in bundle.SCOPES:
                    return self._json_err(400, "scope must be config, data or all")
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    return self._json_err(400, "bad Content-Length")
                if length > _backend.IMPORT_MAX_MB * 1024 ** 2:
                    self.close_connection = True       # don't read the oversized body
                    return self._json_err(413, f"bundle too large: this server accepts up to "
                                               f"{_backend.IMPORT_MAX_MB} MB (PLC_IMPORT_MAX_MB)")
                sid, zpath = bundle.receive_upload(self.rfile, length)
                try:
                    plan = bundle.check_upload(sid, zpath, scope)
                except bundle.BundleError as e:
                    _backend.log(f"{self.via}: import refused: {e}")
                    raise
                c = plan["counts"]
                _backend.log(f"{self.via}: import checked ({plan['scope']}): "
                             + ", ".join(f"{k} {v['new']} new / {v['conflict']} conflicting"
                                         for k, v in c.items() if any(v.values())))
                return self._send(200, json.dumps({"ok": True, "plan": bundle.public_plan(plan)}),
                                  "application/json")
            body = self._read_json()
            if body is None:
                return
            if path == "/api/import/apply":
                choices = body.get("choices") or {}
                if not isinstance(choices, dict):
                    return self._json_err(400, "choices must be an object")
                rep = bundle.apply(body.get("id"), choices, via=self.via)
                return self._send(200, json.dumps({"ok": True, "report": rep}), "application/json")
            if path == "/api/import/cancel":
                bundle.cancel(body.get("id"))
                _backend.log(f"{self.via}: import cancelled")
                return self._send(200, json.dumps({"ok": True}), "application/json")
        except bundle.BundleError as e:
            return self._json_err(400, str(e))
        except Exception as e:
            _backend.log(f"{self.via}: import error: {e.__class__.__name__}: {e}")
            return self._json_err(500, f"import failed ({e.__class__.__name__}); nothing was changed "
                                       "unless the report says so -- see the collector log")
        return self._send(404, "not found", "text/plain")


def start(port: int, backend) -> ThreadingHTTPServer:
    """Start the web UI in a daemon thread. `backend` is the live collector module."""
    global _backend
    _backend = backend
    bundle.init(backend)
    bundle.cleanup(max_age=0, why="at startup")   # staged imports don't survive a restart

    def _expire_imports():                         # an unresolved import is dropped after 30 min
        while True:
            time.sleep(60)
            try:
                bundle.cleanup()
            except Exception:
                pass
    threading.Thread(target=_expire_imports, daemon=True, name="import-expiry").start()
    httpd = backend.QuietHTTPServer((backend.BIND, port), WebHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd
