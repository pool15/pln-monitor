#!/usr/bin/env python3
"""pln-monitor export / import bundles.

A bundle is one zip mirroring the data directory, for moving the config and the
dataset between hosts (e.g. into the container's volume) and for backups:

    manifest.json               format version, app version, export time (UTC),
                                source host, counts, SHA-256 + size per file,
                                settings whose starting value came from the environment
    config/settings.json        Configure-page settings
    config/aliases.json         adapter labels, current only
    config/labels.json          adapter labels and since when (version 2)
    config/environment.txt      the PLC_* values in force at export: reference only,
                                never applied; *_TOKEN / secrets left out
    data/captures/*.csv         tone-map captures
    data/analysis/YYYY-MM-DD.json, YYYY-MM-DD/*.png   daily analyses

Import runs in four steps, the same from the UI and the command line:
  1. check   every member name against an exact allowlist, sizes (zip-bomb guard),
             checksums against the manifest, and each file's content by type; the
             bundle is unpacked into a staging folder inside the data directory
             (DATA_DIR/.import/<id>/). Nothing live changes; any failure refuses
             the whole bundle.
  2. plan    each item is new, identical (skipped) or a conflict
  3. resolve the caller chooses, per conflict, the imported or the existing copy
  4. apply   chosen files move into place under the data lock, settings and
             labels are written atomically and applied, then the retention rules
             run (imported data obeys the current retention settings).

Command line (works without the service running; uses PLC_DATA_DIR):
    bundle.py export [--scope config|data|all] [-o FILE]
    bundle.py import FILE [--scope config|data|all] [--dry-run]
                          [--on-conflict imported|existing]
Without --on-conflict, conflicts are asked about one by one (a terminal is needed).
"""
from __future__ import annotations

import argparse
import csv
import datetime as _dt
import glob
import hashlib
import io
import json
import math
import os
import re
import secrets
import shutil
import socket
import stat
import sys
import threading
import time
import zipfile

FORMAT = "pln-monitor-bundle"
VERSION = 2                     # 2 (pln-monitor 0.2.0) adds config/labels.json
SCOPES = ("config", "data", "all")

# Limits (import). The upload limit itself is PLC_IMPORT_MAX_MB (UI only).
MAX_MEMBERS = 500_000
MAX_UNCOMPRESSED = 8 * 1024 ** 3        # sum of declared sizes
MAX_RATIO = 200                         # per member, for members over 64 KiB
STAGE_TTL = 30 * 60                     # an unresolved staged import is deleted after this
CSV_MAX_ROWS = 20_000
CSV_HEADER = ["carrier", "freq_mhz", "s0", "s1", "s2", "s3", "s4", "s5", "bits_mean"]
PNG_SIG = b"\x89PNG\r\n\x1a\n"

DATE_RE = r"\d{4}-\d{2}-\d{2}"
CHART_RE = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}\.png"
# member name -> (kind, per-file size cap)
_RULES = [
    (re.compile(r"config/settings\.json"), "settings", 1024 ** 2),
    (re.compile(r"config/aliases\.json"), "aliases", 1024 ** 2),
    (re.compile(r"config/labels\.json"), "labels", 8 * 1024 ** 2),
    (re.compile(r"config/environment\.txt"), "environment", 64 * 1024),
    (re.compile(r"data/captures/([0-9A-F]{12}_[0-9A-F]{12}-\d{8}T\d{6}Z-(?:auto|manual)\.csv)"),
     "capture", 4 * 1024 ** 2),
    (re.compile(rf"data/analysis/({DATE_RE})\.json"), "analysis", 32 * 1024 ** 2),
    (re.compile(rf"data/analysis/({DATE_RE})/({CHART_RE})"), "chart", 8 * 1024 ** 2),
]
MANIFEST_MAX = 128 * 1024 ** 2
_SECRET_RE = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|KEY", re.I)

_be = None                      # the collector module (the live one inside the service)
_apply_lock = threading.Lock()  # one apply at a time within the process
_CLI = False                    # set by main(): the command line prints its own report


class BundleError(Exception):
    """The bundle (or a request about it) is refused; the message says why."""


def init(backend) -> None:
    global _be
    _be = backend


def _data_dir() -> str:
    return _be.DATA_DIR


def _stage_root() -> str:
    return os.path.join(_data_dir(), ".import")


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _valid_date(s: str) -> bool:
    try:
        _dt.date.fromisoformat(s)
        return len(s) == 10
    except ValueError:
        return False


def _utc_now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


# ----- export -----------------------------------------------------------------------
def _environment_text() -> str:
    """The PLC_* values in force, as a reference file: lines set in the environment
    as NAME=value, defaults commented. Anything secret-looking is left out."""
    st = _be.settings_state()
    lines = ["# pln-monitor environment at export -- reference only, never applied on import.",
             f"# Exported {_utc_now().strftime('%Y-%m-%d %H:%M:%SZ')} from {socket.gethostname()}.",
             "# Uncommented lines were set in the environment; '# NAME=value' lines are defaults.",
             "# Values that look secret (tokens, keys, passwords) are left out.", ""]
    seen = set()
    for row in st["deployment"]:
        name = row["env"]
        seen.add(name)
        if _SECRET_RE.search(name):
            continue
        lines.append(f"{name}={os.environ[name]}" if name in os.environ else f"# {name}={row['value']}")
    for row in st["settings"]:
        name = row["env"]
        seen.add(name)
        if name in os.environ:
            lines.append(f"{name}={os.environ[name]}")
    for name in sorted(os.environ):
        if name.startswith("PLC_") and name not in seen and not _SECRET_RE.search(name):
            lines.append(f"{name}={os.environ[name]}")
    return "\n".join(lines) + "\n"


def _export_members(scope: str) -> list[tuple[str, str | bytes]]:
    """(member name, source path or bytes) in bundle order."""
    out: list[tuple[str, str | bytes]] = []
    dd = _data_dir()
    if scope in ("config", "all"):
        out.append(("config/settings.json",
                    json.dumps(_be.saved_settings(), indent=2, sort_keys=True).encode()))
        out.append(("config/aliases.json",
                    json.dumps(_be.load_aliases(), indent=2, sort_keys=True).encode()))
        out.append(("config/labels.json",
                    json.dumps(_be.load_labels(), indent=2, sort_keys=True).encode()))
        out.append(("config/environment.txt", _environment_text().encode()))
    if scope in ("data", "all"):
        for f in sorted(glob.glob(os.path.join(_be.CAPTURE_DIR, "*.csv"))):
            name = os.path.basename(f)
            if _be.CAPTURE_NAME_RE.fullmatch(name) and os.path.isfile(f) and not os.path.islink(f):
                out.append((f"data/captures/{name}", f))
        adir = os.path.join(dd, "analysis")
        for f in sorted(glob.glob(os.path.join(adir, "????-??-??.json"))):
            date = os.path.basename(f)[:10]
            if not _valid_date(date) or os.path.islink(f):
                continue
            out.append((f"data/analysis/{date}.json", f))
            for c in sorted(glob.glob(os.path.join(adir, date, "*.png"))):
                if re.fullmatch(CHART_RE, os.path.basename(c)) and not os.path.islink(c):
                    out.append((f"data/analysis/{date}/{os.path.basename(c)}", c))
    return out


def export(out_path: str, scope: str = "all") -> dict:
    """Write a bundle to out_path (atomically). Returns the manifest."""
    if scope not in SCOPES:
        raise BundleError(f"scope must be one of {', '.join(SCOPES)}")
    files: dict[str, dict] = {}
    counts = {"captures": 0, "analyses": 0, "charts": 0, "aliases": 0, "settings": 0}
    tmp = out_path + ".part"
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for name, src in _export_members(scope):
                if isinstance(src, bytes):
                    data = src
                else:
                    try:
                        with open(src, "rb") as fh:
                            data = fh.read()
                    except OSError:
                        continue                  # retired meanwhile
                z.writestr(name, data)
                files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
                if name.startswith("data/captures/"):
                    counts["captures"] += 1
                elif name.endswith(".json") and name.startswith("data/analysis/"):
                    counts["analyses"] += 1
                elif name.endswith(".png"):
                    counts["charts"] += 1
                elif name == "config/aliases.json":
                    counts["aliases"] = len(_be.load_aliases())
                elif name == "config/settings.json":
                    counts["settings"] = len(_be.saved_settings())
            manifest = {
                "format": FORMAT, "version": VERSION, "app_version": getattr(_be, "_VERSION_STR", ""),
                "exported_utc": _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
                "source_host": socket.gethostname(), "scope": scope, "counts": counts,
                "env_settings": sorted(r["key"] for r in _be.settings_state()["settings"]
                                       if r["env"] in os.environ),
                "files": files,
            }
            z.writestr("manifest.json", json.dumps(manifest, indent=1, sort_keys=True))
        os.replace(tmp, out_path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return manifest


def default_name() -> str:
    host = re.sub(r"[^A-Za-z0-9-]", "", socket.gethostname())[:40] or "host"
    return f"pln-export-{host}-{_utc_now().strftime('%Y%m%dT%H%M%SZ')}.zip"


# ----- import: check ------------------------------------------------------------------
def _rule_for(name: str):
    for rx, kind, cap in _RULES:
        m = rx.fullmatch(name)
        if m:
            return kind, cap, m
    return None


def _check_zip_entries(z: zipfile.ZipFile) -> dict[str, tuple[str, int, re.Match | None]]:
    """Structural checks on every member before anything is extracted."""
    infos = z.infolist()
    if len(infos) > MAX_MEMBERS:
        raise BundleError(f"too many files in the bundle ({len(infos)}; max {MAX_MEMBERS})")
    seen: dict[str, tuple[str, int, re.Match | None]] = {}
    total = 0
    for zi in infos:
        name = zi.filename
        if name in seen:
            raise BundleError(f"duplicate file in the bundle: {name[:120]!r}")
        if name == "manifest.json":
            kind, cap, m = "manifest", MANIFEST_MAX, None
        else:
            r = _rule_for(name)
            if r is None:
                raise BundleError(f"unexpected file in the bundle: {name[:120]!r}")
            kind, cap, m = r
        mode = (zi.external_attr >> 16) & 0o170000
        if mode and not stat.S_ISREG(mode):
            raise BundleError(f"not a regular file: {name}")
        if zi.flag_bits & 0x1:
            raise BundleError(f"encrypted file: {name}")
        if zi.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise BundleError(f"unsupported compression: {name}")
        if zi.file_size > cap:
            raise BundleError(f"file too large: {name} ({zi.file_size} bytes; max {cap})")
        if zi.file_size > 65536 and zi.file_size > MAX_RATIO * max(zi.compress_size, 1):
            raise BundleError(f"compression ratio too high: {name}")
        total += zi.file_size
        if total > MAX_UNCOMPRESSED:
            raise BundleError("bundle too large when unpacked")
        seen[name] = (kind, zi.file_size, m)
    if "manifest.json" not in seen:
        raise BundleError("no manifest.json: not a pln-monitor bundle")
    return seen


def _read_member(z: zipfile.ZipFile, name: str, cap: int) -> bytes:
    with z.open(name) as fh:
        data = fh.read(cap + 1)                  # zipfile also enforces the declared size and CRC
    if len(data) > cap:
        raise BundleError(f"file too large: {name}")
    return data


def _check_manifest(raw: bytes, names: set[str]) -> dict:
    try:
        man = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise BundleError("manifest.json is not valid JSON") from None
    if not isinstance(man, dict) or man.get("format") != FORMAT:
        raise BundleError("not a pln-monitor bundle (manifest format)")
    v = man.get("version")
    if not isinstance(v, int) or isinstance(v, bool) or v < 1 or v > VERSION:
        raise BundleError(f"unsupported bundle version {v!r} (this app reads up to {VERSION})")
    files = man.get("files")
    if not isinstance(files, dict):
        raise BundleError("manifest has no file list")
    listed = set(files)
    if listed != names - {"manifest.json"}:
        extra, missing = listed - names, names - {"manifest.json"} - listed
        raise BundleError("manifest doesn't match the bundle's files"
                          + (f"; missing: {sorted(extra)[:3]}" if extra else "")
                          + (f"; unlisted: {sorted(missing)[:3]}" if missing else ""))
    for name, meta in files.items():
        if (not isinstance(meta, dict) or not isinstance(meta.get("sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", meta["sha256"])):
            raise BundleError(f"manifest entry malformed: {name[:120]}")
    return man


def _check_capture(name: str, data: bytes) -> None:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise BundleError(f"{name}: not UTF-8 text") from None
    rows = csv.reader(io.StringIO(text))
    try:
        header = next(rows)
    except StopIteration:
        raise BundleError(f"{name}: empty") from None
    except csv.Error as e:
        raise BundleError(f"{name}: not CSV ({e})") from None
    if header != CSV_HEADER:
        raise BundleError(f"{name}: unexpected columns")
    n = 0
    try:
        for row in rows:
            n += 1
            if n > CSV_MAX_ROWS:
                raise BundleError(f"{name}: too many rows")
            if len(row) != len(CSV_HEADER):
                raise BundleError(f"{name}: row {n} has {len(row)} fields")
            if int(row[0]) < 0:
                raise ValueError("negative carrier")
            for v in row[1:]:
                if not math.isfinite(float(v)):
                    raise ValueError("not finite")
    except (ValueError, csv.Error) as e:
        raise BundleError(f"{name}: row {n}: {e}") from None
    if n == 0:
        raise BundleError(f"{name}: no carriers")
    ts = _be.CAPTURE_NAME_RE.fullmatch(os.path.basename(name)).group(3)
    try:
        _dt.datetime.strptime(ts, "%Y%m%dT%H%M%SZ")
    except ValueError:
        raise BundleError(f"{name}: bad timestamp in the name") from None


def _check_analysis(name: str, date: str, data: bytes) -> None:
    if not _valid_date(date):
        raise BundleError(f"{name}: bad date")
    try:
        obj = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        raise BundleError(f"{name}: not valid JSON") from None
    if not isinstance(obj, dict) or obj.get("date") != date:
        raise BundleError(f"{name}: not a daily analysis for {date}")
    if not isinstance(obj.get("links", []), list) or not all(isinstance(l, dict) for l in obj.get("links", [])):
        raise BundleError(f"{name}: malformed links")
    for k in ("generated_utc",):
        if k in obj:
            try:
                _dt.datetime.fromisoformat(str(obj[k]).replace("Z", "+00:00"))
            except ValueError:
                raise BundleError(f"{name}: bad {k}") from None
    daily = sys.modules.get("daily")
    if daily is not None and hasattr(daily, "render_result"):
        try:                                   # it must render, or the Summary view would break on it
            daily.render_result(obj, _dt.timezone.utc)
        except Exception:
            raise BundleError(f"{name}: can't be displayed by this version") from None


def _check_settings(data: bytes) -> tuple[dict, list[str]]:
    try:
        obj = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        raise BundleError("config/settings.json: not valid JSON") from None
    if not isinstance(obj, dict):
        raise BundleError("config/settings.json: expected an object")
    out, warnings = {}, []
    for k, v in obj.items():
        if k not in _be.SETTINGS_SPEC:
            warnings.append(f"ignored unknown setting {str(k)[:60]!r}")
            continue
        try:
            out[k] = _be.normalise_setting(k, v)
        except ValueError as e:
            raise BundleError(f"config/settings.json: {e}") from None
    return out, warnings


def _check_aliases(data: bytes) -> dict:
    try:
        obj = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        raise BundleError("config/aliases.json: not valid JSON") from None
    if not isinstance(obj, dict) or len(obj) > 10000:
        raise BundleError("config/aliases.json: expected an object of MAC -> label")
    out = {}
    for k, v in obj.items():
        mac = _be.valid_mac(k)
        if not mac or not isinstance(v, str) or _be.clean_alias(v) != v:
            raise BundleError(f"config/aliases.json: bad entry {str(k)[:40]!r}")
        out[mac] = v
    return out


def _check_labels(data: bytes) -> dict:
    try:
        obj = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        raise BundleError("config/labels.json: not valid JSON") from None
    if not isinstance(obj, dict) or len(obj) > 10000:
        raise BundleError("config/labels.json: expected an object of MAC -> labels")
    out = {}
    for k, v in obj.items():
        mac = _be.valid_mac(k)
        try:
            if not mac:
                raise ValueError("not a MAC address")
            out[mac] = _be.labels.check(v, _be.clean_alias)
        except (ValueError, TypeError) as e:
            raise BundleError(f"config/labels.json: {str(k)[:40]!r}: {e}") from None
    return out


def _labels_text(entries: list) -> str:
    """One adapter's labels in a line, for a conflict."""
    names = [e["label"] or "no label" for e in entries]
    if len(entries) == 1:
        return names[0]
    since = _be.fmt_time(_be.labels.parse_time(entries[-1]["from"]))
    return f"{names[-1]} since {since} (before that: {', '.join(names[-2::-1][:3])}{' …' if len(names) > 4 else ''})"


def _same_labels(cur: list, new: list, man: dict) -> bool:
    """A version 1 bundle has no times, so there the current label alone is compared."""
    return cur == new or (man.get("version") == 1 and cur[-1]["label"] == new[-1]["label"])


def _new_stage() -> tuple[str, str]:
    os.makedirs(_stage_root(), exist_ok=True)
    sid = secrets.token_hex(16)
    path = os.path.join(_stage_root(), sid)
    os.mkdir(path)
    return sid, path


def _stage_path(sid: str) -> str:
    if not isinstance(sid, str) or not re.fullmatch(r"[0-9a-f]{32}", sid):
        raise BundleError("unknown or expired import")
    p = os.path.join(_stage_root(), sid)
    if (not os.path.isdir(p) or os.path.islink(p)
            or time.time() - os.path.getmtime(p) > STAGE_TTL):
        raise BundleError("unknown or expired import (each import is kept for 30 minutes, "
                          "and a newer upload replaces it)")
    return p


def cleanup(max_age: float = STAGE_TTL, keep: str | None = None, why: str = "expired") -> None:
    """Delete staged imports older than max_age seconds (all but `keep` when max_age=0)."""
    root = _stage_root()
    if not os.path.isdir(root):
        return
    now = time.time()
    removed = 0
    for name in os.listdir(root):
        p = os.path.join(root, name)
        if name == keep:
            continue
        try:
            if max_age <= 0 or now - os.path.getmtime(p) > max_age:
                if os.path.isdir(p) and not os.path.islink(p):
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    os.remove(p)
                removed += 1
        except OSError:
            pass
    if removed and not _CLI:
        _be.log(f"removed {removed} staged import(s) never applied ({why})")


def check(zip_path: str, scope: str = "all", sid: str | None = None, stage: str | None = None) -> dict:
    """Steps 1-2: validate the bundle at zip_path, unpack it into a staging folder, and
    return the plan (which also carries the staging id). Refuses the whole bundle on
    any failure, leaving nothing staged."""
    if scope not in SCOPES:
        raise BundleError(f"scope must be one of {', '.join(SCOPES)}")
    if sid is None:
        sid, stage = _new_stage()
    try:
        try:
            z = zipfile.ZipFile(zip_path)
        except zipfile.BadZipFile:
            raise BundleError("not a zip file") from None
        except OSError as e:
            raise BundleError(f"can't read it: {e.strerror or e}") from None
        with z:
            entries = _check_zip_entries(z)
            man = _check_manifest(_read_member(z, "manifest.json", MANIFEST_MAX), set(entries))
            files_dir = os.path.join(stage, "files")
            settings, aliases, hist, environment, warnings = None, None, None, "", []
            analysis_dates = {m.group(1) for n, (k, _s, m) in entries.items() if k == "analysis"}
            for name, (kind, size, m) in entries.items():
                if kind == "manifest":
                    continue
                if kind in ("settings", "aliases", "labels", "environment") and scope == "data":
                    continue
                if kind in ("capture", "analysis", "chart") and scope == "config":
                    continue
                data = _read_member(z, name, size)
                if hashlib.sha256(data).hexdigest() != man["files"][name]["sha256"]:
                    raise BundleError(f"checksum mismatch: {name}")
                if kind == "settings":
                    settings, w = _check_settings(data)
                    warnings += w
                    continue
                if kind == "aliases":
                    aliases = _check_aliases(data)
                    continue
                if kind == "labels":
                    hist = _check_labels(data)
                    continue
                if kind == "environment":
                    try:
                        environment = data.decode("utf-8")
                    except UnicodeDecodeError:
                        raise BundleError("config/environment.txt: not UTF-8 text") from None
                    continue
                if kind == "capture":
                    _check_capture(name, data)
                elif kind == "analysis":
                    _check_analysis(name, m.group(1), data)
                elif kind == "chart":
                    if m.group(1) not in analysis_dates:
                        raise BundleError(f"{name}: chart without its day's analysis")
                    if not data.startswith(PNG_SIG):
                        raise BundleError(f"{name}: not a PNG image")
                dest = os.path.join(files_dir, *name.split("/"))
                if not _be.inside(dest, files_dir):
                    raise BundleError(f"bad path: {name}")
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest, "xb") as fh:       # never through an existing file or link
                    fh.write(data)
        if hist is None and aliases is not None:      # version 1: current labels only
            hist = {m: [{"from": None, "label": a}] for m, a in aliases.items() if a}
        plan = _plan(sid, man, scope, settings, hist, environment, warnings, files_dir)
        with open(os.path.join(stage, "plan.json"), "w", encoding="utf-8") as fh:
            json.dump(plan, fh)
        return plan
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


# ----- import: plan -------------------------------------------------------------------
def _day_digest(directory: str, date: str) -> dict[str, str] | None:
    j = os.path.join(directory, date + ".json")
    if not os.path.isfile(j):
        return None
    out = {date + ".json": _sha256_file(j)}
    for c in glob.glob(os.path.join(directory, date, "*.png")):
        out[f"{date}/{os.path.basename(c)}"] = _sha256_file(c)
    return out


def _plan(sid, man, scope, settings, hist, environment, warnings, files_dir) -> dict:
    items: list[dict] = []
    counts = {k: {"new": 0, "identical": 0, "conflict": 0}
              for k in ("captures", "analyses", "aliases", "settings")}

    def add(kind, iid, status, **detail):
        counts[kind][status] += 1
        if status == "conflict":
            items.append({"id": iid, "kind": kind, **detail})

    new_captures = []                           # names that would be added or could replace
    for f in sorted(glob.glob(os.path.join(files_dir, "data", "captures", "*.csv"))):
        name = os.path.basename(f)
        cur = os.path.join(_be.CAPTURE_DIR, name)
        if not os.path.exists(cur):
            add("captures", f"capture:{name}", "new")
            new_captures.append(name)
        elif _sha256_file(cur) == _sha256_file(f):
            add("captures", f"capture:{name}", "identical")
        else:
            p = _be._parse_capture_name(name)
            add("captures", f"capture:{name}", "conflict", name=name,
                existing=f"{os.path.getsize(cur)} bytes", imported=f"{os.path.getsize(f)} bytes",
                link=f"{p['anchor']} → {p['peer']}")
            new_captures.append(name)
    adir_new = os.path.join(files_dir, "data", "analysis")
    adir_cur = os.path.join(_data_dir(), "analysis")
    new_dates = []
    for f in sorted(glob.glob(os.path.join(adir_new, "????-??-??.json"))):
        date = os.path.basename(f)[:10]
        cur = _day_digest(adir_cur, date)
        if cur is None:
            add("analyses", f"analysis:{date}", "new")
            new_dates.append(date)
        elif cur == _day_digest(adir_new, date):
            add("analyses", f"analysis:{date}", "identical")
        else:
            add("analyses", f"analysis:{date}", "conflict", name=date,
                existing=f"{len(cur) - 1} chart(s)", imported=f"{len(_day_digest(adir_new, date)) - 1} chart(s)")
            new_dates.append(date)
    if hist is not None:
        cur = _be.load_labels()
        for mac, es in sorted(hist.items()):
            if mac not in cur:
                add("aliases", f"alias:{mac}", "new")
            elif _same_labels(cur[mac], es, man):
                add("aliases", f"alias:{mac}", "identical")
            else:
                add("aliases", f"alias:{mac}", "conflict", name=mac, existing=_labels_text(cur[mac]),
                    imported=_labels_text(es))
    env_overrides = []   # imported values that will take over from an environment-given starting value
    if settings is not None:
        saved = _be.saved_settings()
        for key, val in sorted(settings.items()):
            env = _be.SETTINGS_SPEC[key][0]
            label = _be.SETTINGS_SPEC[key][3]
            if env in os.environ and key not in saved:
                env_val = _be.normalise_setting(key, os.environ[env])
                if env_val != val:
                    env_overrides.append({"key": key, "label": label, "env": env,
                                          "env_value": env_val, "imported": val})
            if key not in saved:
                add("settings", f"setting:{key}", "new")
            elif saved[key] == val:
                add("settings", f"setting:{key}", "identical")
            else:
                add("settings", f"setting:{key}", "conflict", name=label, existing=saved[key], imported=val)
    return {"id": sid, "created_utc": _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"), "scope": scope,
            "source": {"host": str(man.get("source_host", ""))[:100],
                       "exported_utc": str(man.get("exported_utc", ""))[:40],
                       "app_version": str(man.get("app_version", ""))[:100],
                       "scope": str(man.get("scope", ""))[:10]},
            "counts": counts, "conflicts": items, "env_overrides": env_overrides,
            "retire": _retire_preview(new_captures, new_dates),
            "environment": environment, "warnings": warnings,
            "settings": settings, "labels": hist}


def _retire_preview(new_captures: list[str], new_dates: list[str]) -> dict:
    """How many of the imported items the retention rules would remove straight after
    the import (if every conflict were resolved in favour of the import)."""
    out = {"captures_age": 0, "captures_cap": 0, "analyses": 0,
           "max_age_h": _be.CAPTURE_MAX_AGE_H, "keep": _be.CAPTURE_KEEP, "analysis_keep": _be.ANALYSIS_KEEP}
    cutoff = _utc_now() - _dt.timedelta(hours=_be.CAPTURE_MAX_AGE_H) if _be.CAPTURE_MAX_AGE_H > 0 else None
    survivors: dict[tuple, list[str]] = {}
    for name in new_captures:
        p = _be._parse_capture_name(name)
        dt = _be._cap_dt(name)
        if cutoff and p["origin"] == "auto" and dt and dt < cutoff:
            out["captures_age"] += 1
            continue
        survivors.setdefault((p["anchor"], p["peer"]), []).append(name)
    if _be.CAPTURE_KEEP > 0:
        for (a, b), names in survivors.items():
            existing = {os.path.basename(f) for f in _be.list_captures(a, b)}
            allnames = sorted(existing | set(names))
            if cutoff:
                allnames = [n for n in allnames if not (_be._parse_capture_name(n)["origin"] == "auto"
                                                        and _be._cap_dt(n) < cutoff)]
            dropped = set(allnames[:-_be.CAPTURE_KEEP])
            out["captures_cap"] += len(dropped & set(names))
    if _be.ANALYSIS_KEEP > 0:
        cur = {os.path.basename(f)[:10] for f in glob.glob(os.path.join(_data_dir(), "analysis", "????-??-??.json"))}
        alld = sorted(cur | set(new_dates))
        out["analyses"] = len(set(alld[:-_be.ANALYSIS_KEEP]) & set(new_dates))
    return out


def load_plan(sid: str) -> dict:
    with open(os.path.join(_stage_path(sid), "plan.json"), encoding="utf-8") as fh:
        return json.load(fh)


def public_plan(plan: dict) -> dict:
    """The plan as shown to a person (no internal copies of the config values)."""
    return {k: v for k, v in plan.items() if k not in ("settings", "labels")}


# ----- import: apply ------------------------------------------------------------------
def apply(sid: str, choices: dict | None = None, default: str | None = None, via: str = "") -> dict:
    """Steps 3-4: apply a staged import. `choices` maps each conflict id to "imported"
    or "existing"; `default` answers any conflict not in `choices`. Every conflict must
    be answered. Returns a report."""
    stage = _stage_path(sid)
    plan = load_plan(sid)
    choices = dict(choices or {})
    if default not in (None, "imported", "existing"):
        raise BundleError("default must be 'imported' or 'existing'")
    for k, v in choices.items():
        if v not in ("imported", "existing"):
            raise BundleError(f"choice for {str(k)[:80]!r} must be 'imported' or 'existing'")
    conflict_ids = {c["id"] for c in plan["conflicts"]}
    unknown = set(choices) - conflict_ids
    if unknown:
        raise BundleError(f"not a conflict in this import: {sorted(unknown)[0][:80]!r}")
    undecided = [c for c in conflict_ids if c not in choices and default is None]
    if undecided:
        raise BundleError(f"{len(undecided)} conflict(s) still need a decision")
    take = {c: choices.get(c, default) == "imported" for c in conflict_ids}

    def wanted(iid: str, exists: bool) -> bool:
        return take[iid] if iid in take else not exists   # new -> yes; identical -> skip

    files_dir = os.path.join(stage, "files")
    rep = {"added": 0, "replaced": 0, "kept": 0, "identical": 0}
    if not _apply_lock.acquire(blocking=False):
        raise BundleError("another import is being applied")
    try:
        with _be.data_lock():
            # captures
            src_dir = os.path.join(files_dir, "data", "captures")
            if os.path.isdir(src_dir):
                os.makedirs(_be.CAPTURE_DIR, exist_ok=True)
                for f in sorted(glob.glob(os.path.join(src_dir, "*.csv"))):
                    name = os.path.basename(f)
                    iid = f"capture:{name}"
                    dest = os.path.join(_be.CAPTURE_DIR, name)
                    exists = os.path.exists(dest)
                    if exists and iid not in take:
                        rep["identical"] += 1
                    elif wanted(iid, exists):
                        if not _be.inside(dest, _be.CAPTURE_DIR):
                            raise BundleError(f"bad path: {name}")
                        os.replace(f, dest)
                        rep["replaced" if exists else "added"] += 1
                    else:
                        rep["kept"] += 1
            # analyses (a day = its JSON plus its charts)
            src_dir = os.path.join(files_dir, "data", "analysis")
            adir = os.path.join(_data_dir(), "analysis")
            if os.path.isdir(src_dir):
                os.makedirs(adir, exist_ok=True)
                for f in sorted(glob.glob(os.path.join(src_dir, "????-??-??.json"))):
                    date = os.path.basename(f)[:10]
                    iid = f"analysis:{date}"
                    dest = os.path.join(adir, date + ".json")
                    exists = os.path.exists(dest)
                    if exists and iid not in take:
                        rep["identical"] += 1
                        continue
                    if not wanted(iid, exists):
                        rep["kept"] += 1
                        continue
                    ddir = os.path.join(adir, date)
                    if not (_be.inside(dest, adir) and _be.inside(ddir, adir)):
                        raise BundleError(f"bad path: {date}")
                    if os.path.lexists(ddir):
                        if os.path.islink(ddir) or not os.path.isdir(ddir):
                            os.remove(ddir)
                        else:
                            shutil.rmtree(ddir)
                    if os.path.isdir(os.path.join(src_dir, date)):
                        os.replace(os.path.join(src_dir, date), ddir)
                    os.replace(f, dest)
                    rep["replaced" if exists else "added"] += 1
            # labels
            if plan.get("labels") is not None:
                cur = _be.load_labels()
                changes = {}
                for mac, es in plan["labels"].items():
                    iid = f"alias:{mac}"
                    exists = mac in cur
                    if exists and iid not in take:
                        rep["identical"] += 1
                    elif wanted(iid, exists):
                        # an import can't give two adapters one label at once
                        if len(_be.labels.clashes({**cur, **changes, mac: es})) > \
                                len(_be.labels.clashes({**cur, **changes})):
                            rep["kept"] += 1
                            rep.setdefault("notes", []).append(
                                f"The label of {mac} ({_labels_text(es)}) wasn't imported: another adapter "
                                "here has that label for the same time.")
                            continue
                        changes[mac] = es
                        rep["replaced" if exists else "added"] += 1
                    else:
                        rep["kept"] += 1
                if changes:
                    _be._store_labels({**cur, **changes})
            # settings
            if plan.get("settings") is not None:
                saved = _be.saved_settings()
                changes = {}
                for key, val in plan["settings"].items():
                    iid = f"setting:{key}"
                    exists = key in saved
                    if exists and iid not in take:
                        rep["identical"] += 1
                    elif wanted(iid, exists):
                        changes[key] = val
                        rep["replaced" if exists else "added"] += 1
                    else:
                        rep["kept"] += 1
                if changes:
                    _be.import_settings(changes)
        rep["retired"] = _be.retire_all()          # imported data obeys the current retention
        try:
            _be._refresh_tonemap_metrics()
        except Exception:
            pass
    finally:
        _apply_lock.release()
        shutil.rmtree(stage, ignore_errors=True)
    rep["env_overrides"] = plan.get("env_overrides", [])
    if not _CLI:
        _be.log(f"{via + ': ' if via else ''}import applied: {rep['added']} added, {rep['replaced']} replaced, "
                f"{rep['kept']} kept, {rep['identical']} identical")
    return rep


def cancel(sid: str) -> None:
    shutil.rmtree(_stage_path(sid), ignore_errors=True)


def receive_upload(rfile, length: int) -> tuple[str, str]:
    """Stream an uploaded bundle into a new staging folder (the only one: any other
    staged import is dropped). Returns (id, zip path)."""
    limit = _be.IMPORT_MAX_MB * 1024 ** 2
    if length <= 0:
        raise BundleError("empty upload")
    if length > limit:
        raise BundleError(f"bundle too large ({length // 1024 ** 2} MB; this server accepts up to "
                          f"{_be.IMPORT_MAX_MB} MB, set by PLC_IMPORT_MAX_MB)")
    cleanup(max_age=0, why="replaced by a newer upload")
    sid, stage = _new_stage()
    path = os.path.join(stage, "upload.zip")
    try:
        left = length
        with open(path, "xb") as fh:
            while left > 0:
                chunk = rfile.read(min(left, 1 << 20))
                if not chunk:
                    raise BundleError("upload ended early")
                fh.write(chunk)
                left -= len(chunk)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return sid, path


def check_upload(sid: str, path: str, scope: str) -> dict:
    stage = os.path.dirname(path)
    try:
        plan = check(path, scope, sid=sid, stage=stage)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    return plan


# ----- command line -------------------------------------------------------------------
def _print_plan(plan: dict) -> None:
    s = plan["source"]
    print(f"Bundle from {s['host'] or '?'}, exported {s['exported_utc'] or '?'} "
          f"(app {s['app_version'] or '?'}, scope {s['scope'] or '?'}); importing: {plan['scope']}")
    for kind, c in plan["counts"].items():
        if any(c.values()):
            print(f"  {kind:<9} {c['new']:>6} new  {c['identical']:>6} identical  {c['conflict']:>6} conflicting")
    r = plan["retire"]
    if r["captures_age"] or r["captures_cap"] or r["analyses"]:
        print(f"  Retention will then remove {r['captures_age']} imported scheduled capture(s) older than "
              f"{r['max_age_h']:g} h, {r['captures_cap']} over the {r['keep']}-per-link cap, and "
              f"{r['analyses']} analysis day(s) beyond the newest {r['analysis_keep']}.")
    for o in plan["env_overrides"]:
        print(f"  Note: {o['label']}: the imported value {o['imported']!r} will be used instead of "
              f"{o['env_value']!r} from the environment ({o['env']}).")
    for w in plan["warnings"]:
        print(f"  Warning: {w}")


def _ask_conflicts(plan: dict) -> dict:
    choices: dict = {}
    every = None
    for c in plan["conflicts"]:
        if every:
            choices[c["id"]] = every
            continue
        what = c.get("link", "")
        one = {"captures": "capture", "analyses": "daily analysis", "aliases": "adapter label",
               "settings": "setting"}.get(c["kind"], c["kind"])
        print(f"\nConflict: {one} {c['name']}" + (f" ({what})" if what else ""))
        print(f"  existing: {c['existing']}\n  imported: {c['imported']}")
        while True:
            a = input("  keep [e]xisting, take [i]mported, [E] existing for all, [I] imported for all, [q]uit? ").strip()
            if a in ("e", "i"):
                choices[c["id"]] = "existing" if a == "e" else "imported"
                break
            if a in ("E", "I"):
                every = "existing" if a == "E" else "imported"
                choices[c["id"]] = every
                break
            if a == "q":
                raise KeyboardInterrupt
    return choices


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="pln-monitor export / import (uses PLC_DATA_DIR)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export", help="write a bundle")
    e.add_argument("--scope", choices=SCOPES, default="all")
    e.add_argument("-o", "--output", help="output file (default: pln-export-<host>-<time>.zip)")
    i = sub.add_parser("import", help="check and apply a bundle")
    i.add_argument("file")
    i.add_argument("--scope", choices=SCOPES, default="all")
    i.add_argument("--dry-run", action="store_true", help="check and show the plan; change nothing")
    i.add_argument("--on-conflict", choices=("imported", "existing"),
                   help="answer every conflict in advance (needed without a terminal)")
    args = ap.parse_args(argv)
    global _CLI
    _CLI = True

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import collector                      # noqa: E402  (loads settings from PLC_DATA_DIR + environment)
    init(collector)
    collector.apply_file_privacy()
    try:                                  # optional: lets the check confirm imported analyses render
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "analysis"))
        import daily                      # noqa: F401,E402
    except Exception:
        pass
    try:
        if args.cmd == "export":
            out = args.output or default_name()
            man = export(out, args.scope)
            c = man["counts"]
            print(f"Wrote {out}: {c['captures']} captures, {c['analyses']} analyses, "
                  f"{c['aliases']} labels, {c['settings']} saved settings")
            return 0
        cleanup()
        plan = check(args.file, args.scope)
        _print_plan(plan)
        if args.dry_run:
            cancel(plan["id"])
            print("Dry run: nothing changed.")
            return 0
        choices = {}
        if plan["conflicts"] and not args.on_conflict:
            if not sys.stdin.isatty():
                cancel(plan["id"])
                print("There are conflicts and no terminal to ask: re-run with --on-conflict "
                      "imported|existing.", file=sys.stderr)
                return 2
            try:
                choices = _ask_conflicts(plan)
            except (KeyboardInterrupt, EOFError):
                cancel(plan["id"])
                print("\nCancelled: nothing changed.")
                return 1
        rep = apply(plan["id"], choices, args.on_conflict)
        r = rep["retired"]
        print(f"Imported: {rep['added']} added, {rep['replaced']} replaced, {rep['kept']} kept existing, "
              f"{rep['identical']} identical skipped.")
        for n in rep.get("notes", []):
            print("  " + n)
        print(f"Retention then removed {r['captures_age']} scheduled capture(s) past the age limit, "
              f"{r['captures_cap']} over the per-link cap, {r['analyses']} analysis day(s).")
        if plan.get("settings"):          # labels are read from their file each time
            print("If the service is running, restart it to load imported settings.")
        if plan.get("environment"):
            print("The source's environment (reference only) is in the bundle at config/environment.txt.")
        return 0
    except BundleError as e:
        print(f"Refused: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
