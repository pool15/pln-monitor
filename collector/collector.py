#!/usr/bin/env python3
"""pln-monitor collector: poll QCA7500 adapters, serve Prometheus /metrics.

Stdlib only (no prometheus_client). A background poller shells out to (patched)
open-plc-utils on three cadences (PHY rates and all-links counters; each link's own
statistics; tone maps) and caches metric samples; the /metrics handler serves the
cache and never blocks on a device.

Commands (open-plc-utils). Omitting the device address auto-targets the LOCAL
adapter over the raw interface -- see the header comments in plcstat.c / plctone.c
("the default address is 00:B0:52:00:00:01; omitting the address will
automatically address the local device"). So:

  topology  : plcstat -i IFACE -t                     (Topology2 / VS_SW_VER)
  linkstats : plcstat -i IFACE -d tx -s CSMA-ALL       (VS_LNK_STATS; and -d rx)
  per link  : plcstat -i IFACE -d both -s CSMA-PEER -p PEER   (one remote adapter)
  tonemap   : plctone -i IFACE LOCAL PEER              (patched AV2 tone map)
  check     : int6ktone -i IFACE PEER LOCAL            (decoder cross-check)

Requires raw layer-2 access to the interface: run as root or with CAP_NET_RAW.
The docker-compose grants NET_RAW; a bare-metal run needs sudo. Without it the
tools exit 0 but return nothing, so poll health below treats an empty result
(no local adapter / no TX|RX block / no carriers) as a failed poll, not success.

Deployment config, environment only (all optional except PLC_IFACE):
  PLC_IFACE             host interface the adapter is on    [required]
  PLC_METRICS_PORT      Prometheus /metrics port            [9712]
  PLC_WEB_PORT          web-UI port                         [8080]
  PLC_SCRAPE_INTERVAL   topology + link-stats cadence (s)   [15]
  PLC_ADAPTERS          'auto' or a CSV peer-MAC allowlist  [auto]
  PLC_PLCSTAT / PLC_PLCTONE / PLC_INT6KTONE   binaries      [on PATH]
  PLC_CMD_TIMEOUT, PLC_RATES_TIMEOUT  command timeouts (s)  [20, 5]
  PLC_DATA_DIR          captures, settings, analysis        [/data]
  PLC_BIND              address both servers listen on       [all interfaces]
  PLC_UI_TOKEN          if set, every web-UI change (POST) must carry it, and
                        import from the UI is available      [unset]
  PLC_IMPORT_MAX_MB     largest bundle the UI accepts (MB)   [512]
  PLC_PRIVATE_FILES     1: files written owner-only (umask 077); 0: the process
                        umask                                [1 in a container, else 0]
  PLC_REG_PROFILES_FILE the regulatory profiles to load      [regulatory/profiles.json]

Runtime settings (SETTINGS_SPEC below): edited in the web UI's Configure page,
saved to DATA_DIR/settings.json and applied live. One given in the environment is a
starting value, used until a value is saved in the UI: PLC_TIME_ZONE, PLC_REG_PROFILE, PLC_SPECTRAL_INTERVAL,
PLC_REVERSE_CAPTURES, PLC_CAPTURE_MAX_AGE_H, PLC_CAPTURE_KEEP,
PLC_ANALYSIS_TIME, PLC_ANALYSIS_KEEP, PLC_XCHECK_INTERVAL.

The web UI (web/webui.py) runs in this process on PLC_WEB_PORT; it reuses the
device access and discovery here and renders spectra with plot_tonemap. Captures
persist as CSVs under PLC_DATA_DIR/captures so the slow poller also builds the
history the waterfall view needs.

Offline: `collector.py --render-samples DIR` builds and prints the exposition
once from sample captures (topology.txt, linkstats.txt, tonemap-*.txt) in DIR,
without touching a device -- used for testing and as a format sanity check.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import datetime as _dt
import glob
import ipaddress
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
try:
    import fcntl                     # cross-process data lock (import CLI vs the service)
except ImportError:                  # not on Windows; the in-process lock still applies
    fcntl = None
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ----- memory: keep glibc's allocator from hoarding ------------------------------
# Each request thread can get its own malloc arena, and freed memory stays in the
# arena, so the resident size ratchets up to the high-water mark of the biggest
# jobs (waterfall renders, the daily analysis) times the number of arenas. Cap the
# arenas at 2 (unless MALLOC_ARENA_MAX is already set) before any thread starts, and
# trim after heavy jobs (release_memory). glibc only; a no-op elsewhere.
try:
    import ctypes
    import ctypes.util
    _libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")
    _malloc_trim = _libc.malloc_trim
    _malloc_trim.argtypes = [ctypes.c_size_t]
    if "MALLOC_ARENA_MAX" not in os.environ:
        _libc.mallopt(-8, 2)              # M_ARENA_MAX
except (OSError, AttributeError):
    _malloc_trim = None
from statistics import mean

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import linkstats_parse  # noqa: E402
import labels           # noqa: E402
import plctone_parse    # noqa: E402
import topology_parse   # noqa: E402
import regprofile       # noqa: E402

# ----- config -------------------------------------------------------------
# Deployment settings: environment only (fixed for the life of the process).
IFACE = os.environ.get("PLC_IFACE", "").strip()      # required to serve; no guess
METRICS_PORT = int(os.environ.get("PLC_METRICS_PORT", "9712"))
FAST = int(os.environ.get("PLC_SCRAPE_INTERVAL", "15"))
_adapters = os.environ.get("PLC_ADAPTERS", "auto").strip()
TARGETS = [] if _adapters.lower() in ("", "auto") else [m.strip().upper() for m in _adapters.split(",") if m.strip()]
PLCSTAT = os.environ.get("PLC_PLCSTAT", "plcstat")
PLCTONE = os.environ.get("PLC_PLCTONE", "plctone")
INT6KTONE = os.environ.get("PLC_INT6KTONE", "int6ktone")   # independent receive-map reader, for the cross-check
CMD_TIMEOUT = int(os.environ.get("PLC_CMD_TIMEOUT", "20"))
RATES_TIMEOUT = int(os.environ.get("PLC_RATES_TIMEOUT", "5"))   # short timeout for the UI's rate polls


def _version() -> str:
    """The release version: PLN_VERSION if set (the container image records the release
    tag at build time), else `git describe` in a checkout (e.g. 0.1.0-3-gabc1234), else
    "dev". Releases are tagged vMAJOR.MINOR.PATCH (docs/releasing.md)."""
    env = os.environ.get("PLN_VERSION", "").strip().lstrip("v")
    if env and re.fullmatch(r"[0-9A-Za-z.+-]{1,40}", env):
        return env
    try:
        out = subprocess.run(["git", "describe", "--tags", "--match", "v[0-9]*", "--dirty"],
                             cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             capture_output=True, text=True, timeout=3)
        v = out.stdout.strip().lstrip("v")
        if out.returncode == 0 and re.fullmatch(r"[0-9A-Za-z.+-]{1,60}", v):
            return v
    except Exception:
        pass
    return "dev"


VERSION = _version()
DATA_DIR = os.environ.get("PLC_DATA_DIR", "/data")
WEB_PORT = int(os.environ.get("PLC_WEB_PORT", "8080"))
BIND = os.environ.get("PLC_BIND", "").strip()          # "" = all interfaces
UI_TOKEN = os.environ.get("PLC_UI_TOKEN", "")
IMPORT_MAX_MB = int(os.environ.get("PLC_IMPORT_MAX_MB", "512"))
IN_CONTAINER = os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")
_priv = os.environ.get("PLC_PRIVATE_FILES", "").strip().lower()
PRIVATE_FILES = IN_CONTAINER if _priv == "" else _priv in ("1", "true", "yes", "on")
CAPTURE_DIR = os.path.join(DATA_DIR, "captures")
ALIAS_FILE = os.path.join(DATA_DIR, "aliases.json")
LABELS_FILE = os.path.join(DATA_DIR, "labels.json")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
COUNTERS_FILE = os.path.join(DATA_DIR, "counter-offsets.json")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_WEB_DIR = os.path.join(_ROOT, "web")
_ANALYSIS_DIR = os.path.join(_ROOT, "analysis")

# Runtime settings: editable in the web UI's Configure page and applied live. A value
# saved from the UI (DATA_DIR/settings.json) comes first, then the environment
# variable, then the built-in default (_effective).
# Each: key -> (env var, type, default, label, help). Applied to the module globals
# below by _apply_settings(); the pollers re-read those globals every cycle.
SETTINGS_SPEC = {
    "time_zone": ("PLC_TIME_ZONE", "tz", "UTC",
                  "Time zone",
                  "How times are shown throughout, and the zone the daily analysis time and its day/night "
                  "split use: UTC, the host's own zone, or a named zone (e.g. Europe/London). Stored data "
                  "and file names stay in UTC."),
    "reg_profile": ("PLC_REG_PROFILE", "profile", "",
                    "Regulatory profile",
                    "Which bands count as expected regulatory notches rather than channel gaps. "
                    "Changes interpretation only, not what the adapters do."),
    "spectral_interval": ("PLC_SPECTRAL_INTERVAL", "int", "300",
                          "Capture interval (s)",
                          "How often the local adapter captures each link's tone map. 0 = on-demand "
                          "only. The daily analysis needs scheduled captures."),
    "reverse_captures": ("PLC_REVERSE_CAPTURES", "bool", "0",
                         "Reverse-direction captures",
                         "Also capture each link's reverse direction (peer to local adapter), so the "
                         "daily analysis can separate wiring loss from noise at one end. Doubles "
                         "tone-map traffic."),
    "capture_max_age_h": ("PLC_CAPTURE_MAX_AGE_H", "float", "24",
                          "Keep scheduled captures (h)",
                          "Scheduled (auto) captures older than this are removed. 0 = keep. Manual "
                          "captures aren't removed by age, only by the cap below."),
    "capture_keep": ("PLC_CAPTURE_KEEP", "int", "320",
                     "Max captures per link",
                     "Safety cap on stored captures per link, auto and manual: the oldest go first. 0 = no cap."),
    "analysis_time": ("PLC_ANALYSIS_TIME", "time", "06:00",
                      "Daily analysis time",
                      "When the daily analysis runs, over the previous 24 h, as HH:MM in the time zone "
                      "above (following daylight-saving changes). "
                      "Blank = scheduled runs off (Run now still works)."),
    "analysis_keep": ("PLC_ANALYSIS_KEEP", "int", "30",
                      "Keep daily analyses",
                      "How many daily analysis results to keep (one per day); older ones are removed "
                      "after each run. 0 = keep all."),
    "xcheck_interval": ("PLC_XCHECK_INTERVAL", "int", "3600",
                        "Decoder check interval (s)",
                        "How often the tone-map decoder is cross-checked against the independent "
                        "receive-map reader. 0 = off."),
}
_MIN_NONZERO = {"spectral_interval": 60, "xcheck_interval": 60}
# Upper bounds: only rule out nonsense values.
_MAX = {"spectral_interval": 7 * 86400, "xcheck_interval": 7 * 86400, "capture_max_age_h": 8760,
        "capture_keep": 100000, "analysis_keep": 3650}
_settings_lock = threading.Lock()
_settings_saved: dict = {}       # values saved from the UI (settings.json)
_settings_source: dict = {}      # key -> "ui" | "env" | "default"
_settings_warnings: list = []    # bad saved values ignored at load

SLOW = 300
REVERSE_CAPTURES = False
CAPTURE_MAX_AGE_H = 24.0
CAPTURE_KEEP = 320
ANALYSIS_TIME = "06:00"
ANALYSIS_KEEP = 30
XCHECK_INTERVAL = 3600
REG_PROFILE = None               # regprofile.Profile
TZ_SETTING = "UTC"               # "UTC" | "host" | an IANA zone name
TZ = _dt.timezone.utc            # the resolved display zone (tzinfo)
TZ_NAME = "UTC"
PSD_CEILING_MHZ = 30.0


def _parse_setting(key: str, raw) -> object:
    """Validate and convert one setting value; raises ValueError with a readable message."""
    env, typ, _default, label, _help = SETTINGS_SPEC[key]
    s = "" if raw is None else str(raw).strip()
    if typ == "profile":
        _default_key, profs = regprofile.load_all()
        s = s or _default_key
        if s not in profs:
            raise ValueError(f"{label}: unknown profile {s!r} (available: {', '.join(profs)})")
        return profs[s]
    if typ == "tz":
        s = s or "UTC"
        if s.upper() == "UTC":
            return "UTC"
        if s.lower() == "host":
            return "host"
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(s)
        except Exception:
            raise ValueError(f"{label}: unknown time zone {s!r} (use UTC, host, or a name like Europe/London)") from None
        return s
    if typ == "bool":
        if s.lower() in ("1", "true", "yes", "on"):
            return True
        if s.lower() in ("0", "false", "no", "off", ""):
            return False
        raise ValueError(f"{label}: expected on/off, got {s!r}")
    if typ == "time":
        if s == "":
            return ""
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            raise ValueError(f"{label}: expected HH:MM, got {s!r}")
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    try:
        v = int(s) if typ == "int" else float(s)
    except ValueError:
        raise ValueError(f"{label}: expected a number, got {s!r}") from None
    if v < 0:
        raise ValueError(f"{label}: must be 0 or more")
    lo = _MIN_NONZERO.get(key)
    if lo and 0 < v < lo:
        raise ValueError(f"{label}: must be 0 (off) or at least {lo}")
    hi = _MAX.get(key)
    if hi is not None and v > hi:
        raise ValueError(f"{label}: must be at most {hi}")
    if typ == "float" and v != v:      # NaN
        raise ValueError(f"{label}: expected a number, got {s!r}")
    return v


def _fallback(key: str):
    """(value, source) a setting takes when the UI hasn't saved one: the environment,
    else the built-in default."""
    env, _typ, default, _label, _help = SETTINGS_SPEC[key]
    if env in os.environ:
        return _parse_setting(key, os.environ[env]), "env"
    return _parse_setting(key, default), "default"


def _effective(key: str):
    """(value, source) for a setting: the UI-saved value, then the environment, then the
    built-in default. The environment gives a deployment its starting values; the
    operator can change any of them in the UI (docs/design.md, section 10)."""
    if key in _settings_saved:
        try:
            return _parse_setting(key, _settings_saved[key]), "ui"
        except ValueError as e:
            _settings_warnings.append(f"ignored saved setting ({e})")
    return _fallback(key)


def _apply_settings() -> None:
    global SLOW, REVERSE_CAPTURES, CAPTURE_MAX_AGE_H, CAPTURE_KEEP, ANALYSIS_TIME, ANALYSIS_KEEP
    global XCHECK_INTERVAL, REG_PROFILE, PSD_CEILING_MHZ
    vals = {}
    for key in SETTINGS_SPEC:
        vals[key], _settings_source[key] = _effective(key)
    SLOW = vals["spectral_interval"]
    REVERSE_CAPTURES = vals["reverse_captures"]
    CAPTURE_MAX_AGE_H = float(vals["capture_max_age_h"])
    CAPTURE_KEEP = vals["capture_keep"]
    ANALYSIS_TIME = vals["analysis_time"]
    ANALYSIS_KEEP = vals["analysis_keep"]
    XCHECK_INTERVAL = vals["xcheck_interval"]
    REG_PROFILE = vals["reg_profile"]
    PSD_CEILING_MHZ = REG_PROFILE.psd_step_mhz
    global TZ_SETTING, TZ, TZ_NAME
    TZ_SETTING = vals["time_zone"]
    TZ_NAME, TZ = _resolve_zone(TZ_SETTING)


def _host_zone() -> tuple[str, object]:
    """The host's own zone: $TZ, else /etc/localtime's zoneinfo name, else its current
    fixed offset (which won't follow daylight-saving changes)."""
    from zoneinfo import ZoneInfo
    name = os.environ.get("TZ", "").lstrip(":")
    if not name:
        try:
            link = os.path.realpath("/etc/localtime")
            if "zoneinfo/" in link:
                name = link.split("zoneinfo/", 1)[1]
        except OSError:
            name = ""
    if name:
        try:
            return name, ZoneInfo(name)
        except Exception:
            pass
    tz = _dt.datetime.now().astimezone().tzinfo
    return f"host offset {_dt.datetime.now(tz).strftime('%Z')}", tz


def _resolve_zone(setting: str) -> tuple[str, object]:
    from zoneinfo import ZoneInfo
    if setting == "UTC":
        return "UTC", _dt.timezone.utc
    if setting == "host":
        return _host_zone()
    return setting, ZoneInfo(setting)


def fmt_time(t: _dt.datetime, fmt: str = "%Y-%m-%d %H:%M %Z") -> str:
    """A (UTC) datetime shown in the configured display zone."""
    return t.astimezone(TZ).strftime(fmt)


def _load_saved_settings() -> None:
    global _settings_saved
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as fh:
            raw = json.load(fh)
        _settings_saved = {k: v for k, v in raw.items() if k in SETTINGS_SPEC}
    except FileNotFoundError:
        _settings_saved = {}
    except Exception as e:
        _settings_saved = {}
        _settings_warnings.append(f"could not read {SETTINGS_FILE} ({e.__class__.__name__}); using defaults")


# A bad environment value is a deployment error: fail at startup.
_load_saved_settings()
try:
    _apply_settings()
except ValueError as _e:
    raise SystemExit(f"pln-monitor: bad setting in the environment -- {_e}")


def _display(key: str, v) -> object:
    if SETTINGS_SPEC[key][1] == "profile":
        return v.key
    return v


def settings_state() -> dict:
    """Runtime settings (all editable; the environment only supplies starting values)
    and the read-only deployment settings, for the UI's Configure page."""
    _default_key, profs = regprofile.load_all()
    rows = []
    for key, (env, typ, default, label, helptext) in SETTINGS_SPEC.items():
        val = _display(key, _effective(key)[0])
        fb_val, fb_src = _fallback(key)
        row = {"key": key, "env": env, "type": typ, "label": label, "help": helptext,
               "value": val, "default": _display(key, _parse_setting(key, default)),
               "source": _settings_source.get(key, "default"),
               # what the setting returns to if its saved value is reset
               "fallback": _display(key, fb_val), "fallback_source": fb_src}
        if typ == "tz":
            try:
                from zoneinfo import available_timezones
                zones = sorted(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/")))
            except Exception:
                zones = []
            row["choices"] = [{"key": "UTC", "name": "UTC"},
                              {"key": "host", "name": f"host ({_host_zone()[0]})"}] + \
                             [{"key": z, "name": z} for z in zones]
        if typ == "profile":
            row["choices"] = [{"key": p.key, "name": p.name,
                               "verified": any(b.get("verified") for b in p.bands)}
                              for p in profs.values()]
        if key in _MIN_NONZERO:
            row["min_nonzero"] = _MIN_NONZERO[key]
        if key in _MAX:
            row["max"] = _MAX[key]
        rows.append(row)
    deployment = [
        ("PLC_IFACE", IFACE), ("PLC_ADAPTERS", ",".join(TARGETS) if TARGETS else "auto"),
        ("PLC_METRICS_PORT", METRICS_PORT), ("PLC_WEB_PORT", WEB_PORT),
        ("PLC_SCRAPE_INTERVAL", FAST), ("PLC_DATA_DIR", DATA_DIR),
        ("PLC_PLCSTAT", PLCSTAT), ("PLC_PLCTONE", PLCTONE), ("PLC_INT6KTONE", INT6KTONE),
        ("PLC_CMD_TIMEOUT", CMD_TIMEOUT), ("PLC_RATES_TIMEOUT", RATES_TIMEOUT),
        ("PLC_REG_PROFILES_FILE", regprofile.PROFILES_FILE),
        ("PLC_BIND", BIND or "all interfaces"),
        ("PLC_UI_TOKEN", "set" if UI_TOKEN else "not set"),      # never the value
        ("PLC_IMPORT_MAX_MB", IMPORT_MAX_MB),
        ("PLC_PRIVATE_FILES", "on" if PRIVATE_FILES else "off"),
    ]
    return {"settings": rows,
            "deployment": [{"env": k, "value": str(v), "source": "env" if k in os.environ else "default"}
                           for k, v in deployment],
            "warnings": list(dict.fromkeys(_settings_warnings))}


def update_settings(changes: dict, via: str = "the UI") -> dict:
    """Validate, persist and apply settings changed from the UI. A value of null resets
    the setting: its saved value is removed, so the environment's value (or the
    built-in default) applies again. All-or-nothing: any invalid value rejects the
    whole request."""
    errors = []
    parsed, resets = {}, []
    for key, raw in (changes or {}).items():
        if key not in SETTINGS_SPEC:
            errors.append(f"unknown setting {key!r}")
            continue
        if raw is None:
            resets.append(key)
            continue
        try:
            parsed[key] = _display(key, _parse_setting(key, raw))
        except ValueError as e:
            errors.append(str(e))
    if errors:
        return {"ok": False, "errors": errors, **settings_state()}
    _save_settings(parsed, via, resets)
    return {"ok": True, "errors": [], **settings_state()}


def _save_settings(parsed: dict, via: str, resets: list | None = None) -> None:
    """Merge already-validated values (display form) into settings.json, drop the keys
    in `resets`, and apply the result live."""
    resets = [k for k in (resets or []) if k not in parsed]
    with _settings_lock:
        old_profile = REG_PROFILE.key
        old_xcheck = XCHECK_INTERVAL
        saved = dict(_settings_saved)
        saved.update(parsed)
        for k in resets:
            saved.pop(k, None)
        write_json_atomic(SETTINGS_FILE, saved)
        _settings_saved.clear()
        _settings_saved.update(saved)
        _apply_settings()
    if REG_PROFILE.key != old_profile:
        _refresh_tonemap_metrics()     # re-label/re-count the gap metric under the new profile
    if XCHECK_INTERVAL != old_xcheck:
        _xcheck["next_at"] = 0.0       # run the decoder check promptly on the new schedule
    parts = [f"{k}={v}" for k, v in parsed.items()]
    parts += [f"{k} reset ({'environment' if _settings_source[k] == 'env' else 'default'}: "
              f"{_display(k, _effective(k)[0])})" for k in resets]
    if parts:
        log(f"{via}: settings changed: {', '.join(parts)}")


def normalise_setting(key: str, raw):
    """A setting value validated and in the form settings.json stores (ValueError if bad)."""
    if key not in SETTINGS_SPEC:
        raise ValueError(f"unknown setting {key!r}")
    return _display(key, _parse_setting(key, raw))


def saved_settings() -> dict:
    return dict(_settings_saved)


def import_settings(values: dict) -> None:
    """Save imported settings (already validated by normalise_setting). Like a UI save,
    they take precedence over values given in the environment."""
    if values:
        _save_settings({k: normalise_setting(k, v) for k, v in values.items()}, "import")

# metric name -> (type, help); names absent here render as untyped gauges.
META = {
    "plc_up": ("gauge", "1 if the collector process is running"),
    "plc_member_count": ("gauge", "Adapters visible on the powerline network"),
    "plc_station_count": ("gauge", "Remote stations visible from the local vantage"),
    "plc_station_info": ("gauge", "Per-adapter identity labels (always 1)"),
    "plc_link_up": ("gauge", "1 if a remote station reports PHY rates"),
    "plc_tx_phy_rate_mbps": ("gauge", "Negotiated TX PHY rate from topology"),
    "plc_rx_phy_rate_mbps": ("gauge", "Negotiated RX PHY rate from topology"),
    "plc_tx_pbs_pass_total": ("counter", "TX physical blocks passed (VS_LNK_STATS)"),
    "plc_tx_pbs_fail_total": ("counter", "TX physical blocks failed"),
    "plc_tx_mpdu_ackd_total": ("counter", "TX MPDUs acknowledged"),
    "plc_tx_mpdu_fail_total": ("counter", "TX MPDUs failed"),
    "plc_tx_mpdu_coll_total": ("counter", "TX MPDU collisions"),
    "plc_rx_pbs_pass_total": ("counter", "RX physical blocks passed"),
    "plc_rx_pbs_fail_total": ("counter", "RX physical blocks failed"),
    "plc_rx_mpdu_ackd_total": ("counter", "RX MPDUs acknowledged"),
    "plc_rx_mpdu_fail_total": ("counter", "RX MPDUs failed"),
    "plc_rx_ber_pass_total": ("counter", "RX FEC bits passed"),
    "plc_rx_ber_fail_total": ("counter", "RX FEC bits failed"),
    "plc_rx_fec_ber_pct": ("gauge", "RX FEC bit-error rate (percent, point-in-time)"),
    "plc_link_tx_pbs_pass_total": ("counter", "TX physical blocks passed on the link to one remote adapter"),
    "plc_link_tx_pbs_fail_total": ("counter", "TX physical blocks failed on the link to one remote adapter"),
    "plc_link_rx_pbs_pass_total": ("counter", "RX physical blocks passed on the link from one remote adapter"),
    "plc_link_rx_pbs_fail_total": ("counter", "RX physical blocks failed on the link from one remote adapter"),
    "plc_linkstats_counter_drops_total": ("counter", "Times an all-links counter fell (an adapter left or restarted) and was carried forward"),
    "plc_active_carriers": ("gauge", "Carriers carrying >0 bits in the tone map"),
    "plc_mean_bits_per_carrier": ("gauge", "Mean bits/carrier over active carriers"),
    "plc_band_edge_mhz": ("gauge", "Frequency of the highest active carrier"),
    "plc_channel_gap_carriers": ("gauge", "Dead carriers below the PSD step outside the regulatory profile's notches (channel gaps)"),
    "plc_poll_ok": ("gauge", "1 if the last poll of this source succeeded"),
    "plc_tonemap_xcheck_ok": ("gauge", "1 if the AV2 tone-map decode agrees with the independent receive map (0 also when the check couldn't run; see plc_tonemap_xcheck_ran)"),
    "plc_tonemap_xcheck_ran": ("gauge", "1 if the last decoder cross-check could compare the two readers; 0 if a read failed or returned too few carriers"),
    "plc_tonemap_xcheck_match_ratio": ("gauge", "Fraction of carrier-slot cells (carriers 0-1153) identical between the two readers"),
    "plc_tonemap_xcheck_shift_carriers": ("gauge", "Carrier offset that best aligns the two readers (0 = correctly numbered)"),
    "plc_tonemap_xcheck_timestamp_seconds": ("gauge", "Unix time of the last decoder cross-check attempt"),
    "plc_last_poll_timestamp_seconds": ("gauge", "Unix time of the last successful poll"),
    "plc_poll_duration_seconds": ("gauge", "Wall-clock duration of the last poll"),
    "plc_collector_uptime_seconds": ("gauge", "Collector process uptime"),
    "plc_collector_resident_memory_bytes": ("gauge", "Collector RSS"),
    "plc_collector_cpu_seconds_total": ("counter", "Collector CPU time (user+sys)"),
    "plc_collector_open_fds": ("gauge", "Collector open file descriptors"),
    "plc_collector_info": ("gauge", "Collector build and runtime labels (always 1)"),
}

# ----- shared cache -------------------------------------------------------
_lock = threading.Lock()
_buckets: dict[str, list[tuple[str, dict, float]]] = {"topology": [], "linkstats": [], "links": [], "tonemap": [], "health": [], "xcheck": []}
_discovered = {"local": None, "stations": []}
_adapter_info: dict = {}   # mac -> role, location, chipset, firmware, last_seen (from the topology poll)
_scrapes = {"count": 0, "last": None, "client": None}   # Prometheus /metrics requests
_start = time.time()
_last_auto_capture: float | None = None   # unix time of the last successful scheduled capture
_xcheck: dict = {"result": None, "next": 0, "next_at": 0.0}   # last result; rotation index; next run (unix)


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _commit() -> str:
    """The short git commit the collector runs from: PLN_COMMIT if set (the container
    image records it at build time), else the checkout's HEAD, else ""."""
    env = re.sub(r"[^0-9a-f]", "", os.environ.get("PLN_COMMIT", "").lower())[:7]
    if env:
        return env
    try:
        head = _read_text(os.path.join(_ROOT, ".git", "HEAD")).strip()
        if head.startswith("ref:"):
            ref = head.split(" ", 1)[1]
            sha = _read_text(os.path.join(_ROOT, ".git", ref)).strip()[:7]
        else:
            sha = head[:7]
        return sha
    except Exception:
        return ""


_COMMIT = _commit()
_VERSION_STR = f"{VERSION} ({_COMMIT})" if _COMMIT else VERSION


def _set(bucket: str, samples: list[tuple[str, dict, float]]) -> None:
    with _lock:
        _buckets[bucket] = samples


# ----- exposition rendering ----------------------------------------------
def _esc(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _fmt(x: float) -> str:
    x = float(x)
    if x != x:
        return "NaN"
    if x == float("inf"):
        return "+Inf"
    if x == float("-inf"):
        return "-Inf"
    if x.is_integer():
        return str(int(x))
    return repr(x)


def render(samples: list[tuple[str, dict, float]]) -> str:
    families: dict[str, list[tuple[dict, float]]] = {}
    for name, labels, value in samples:
        families.setdefault(name, []).append((labels, value))
    out: list[str] = []
    for name in sorted(families):
        typ, helptext = META.get(name, ("gauge", name))
        out.append(f"# HELP {name} {helptext}")
        out.append(f"# TYPE {name} {typ}")
        for labels, value in families[name]:
            lbl = ("{" + ",".join(f'{k}="{_esc(v)}"' for k, v in labels.items()) + "}") if labels else ""
            out.append(f"{name}{lbl} {_fmt(value)}")
    return "\n".join(out) + "\n"


# ----- metric builders (pure; take command output text) -------------------
def build_topology(text: str):
    return _topology_from(topology_parse.parse(text))


def _topology_from(cap: dict):
    """(metrics, local MAC or None, station MACs) from a parsed plcstat -t reply."""
    local = cap["local"]["mac"] if cap["local"] else None
    stations = [m["mac"] for m in cap["stations"]]
    return list(topology_parse.to_metrics(cap)), local, stations


def build_linkstats(text: str, device: str | None, guard: "_CounterGuard | None" = None):
    cap = linkstats_parse.parse(text)
    labels = {"device": device} if device else {}
    metrics = linkstats_parse.to_metrics(cap)
    if guard is not None:
        metrics = guard.apply(device or "", metrics)
    samples = [(name, dict(labels), value) for name, value in metrics.items()]
    ok = bool(cap.get("tx") or cap.get("rx"))  # empty output (no access) -> not ok
    return samples, ok


class _CounterGuard:
    """Keeps the all-links link-statistics counters from going backwards.

    The adapter's CSMA-ALL figures are the sum over its current links, so when a
    remote adapter leaves the network its link's counts drop out and every total
    falls; when the adapter itself restarts they fall to near zero. Prometheus takes
    any fall as a counter reset and counts the whole new value as fresh traffic,
    which shows as a huge false spike in every rate() panel. So when a total falls,
    the fall is added to an offset for that counter and the exported value carries
    on from where it was: the traffic in that one poll interval is lost, nothing
    else. Exported values therefore differ from what plcstat prints.

    The offsets and last raw values are kept in COUNTERS_FILE so a collector restart
    doesn't undo them: written when an offset changes, every SAVE_EVERY seconds
    otherwise, and on shutdown (SIGTERM). A fall that happens while the collector
    is down is caught at startup if the total is then below the last saved value."""
    SAVE_EVERY = 300

    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()
        self.state: dict = {}           # "device|name" -> {"raw": n, "offset": n}
        self.drops: dict = {}           # device -> count (since start)
        self.saved = 0.0
        self.dirty = False
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            for k, v in (data.get("counters") or {}).items():
                if isinstance(k, str) and isinstance(v, dict):
                    raw, off = v.get("raw"), v.get("offset")
                    if all(isinstance(x, (int, float)) and x >= 0 for x in (raw, off)):
                        self.state[k] = {"raw": raw, "offset": off}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as e:
            log(f"counter offsets in {path} unreadable ({e.__class__.__name__}); starting afresh")

    def apply(self, device: str, metrics: dict) -> dict:
        out = dict(metrics)
        changed = False
        with self.lock:
            for name, raw in metrics.items():
                if not name.endswith("_total") or not isinstance(raw, (int, float)):
                    continue
                st = self.state.setdefault(f"{device}|{name}", {"raw": raw, "offset": 0})
                if raw < st["raw"]:
                    st["offset"] += st["raw"] - raw
                    changed = True
                st["raw"] = raw
                out[name] = raw + st["offset"]
            if changed:
                self.drops[device] = self.drops.get(device, 0) + 1
            self.dirty = True
            out["plc_linkstats_counter_drops_total"] = self.drops.get(device, 0)
        if changed or time.time() - self.saved >= self.SAVE_EVERY:
            self.save()
        return out

    def save(self) -> None:
        with self.lock:
            if not self.dirty:
                return
            data = {"version": 1, "counters": {k: dict(v) for k, v in self.state.items()}}
            self.dirty = False
            self.saved = time.time()
        try:
            write_json_atomic(self.path, data)
        except OSError as e:
            _condition("counter-offsets", True, f"can't save counter offsets to {self.path}: {e}")
        else:
            _condition("counter-offsets", False, cleared="counter offsets saved again")


_COUNTERS: "_CounterGuard | None" = None


def _in_notch(fq: float) -> bool:
    return REG_PROFILE.in_notch(fq)


def tonemap_summary(cap: dict) -> dict:
    cs = cap["carriers"]
    active = [c for c in cs if c["bits_mean"] > 0]
    af = [c["freq_mhz"] for c in active]
    start_f = min(af) if af else 0.0
    band_edge = max(af) if af else 0.0
    gaps = sum(1 for c in cs
               if start_f <= c["freq_mhz"] < PSD_CEILING_MHZ
               and not _in_notch(c["freq_mhz"]) and c["bits_mean"] <= 0)
    return {
        "active": float(len(active)),
        "mean_bits": round(mean(c["bits_mean"] for c in active), 4) if active else 0.0,
        "band_edge": band_edge,
        "gaps": float(gaps),
    }


def build_tonemap(text: str, peer: str):
    cap = plctone_parse.parse(text)
    s = tonemap_summary(cap)
    lbl = {"peer": peer}
    samples = [
        ("plc_active_carriers", dict(lbl), s["active"]),
        ("plc_mean_bits_per_carrier", dict(lbl), s["mean_bits"]),
        ("plc_band_edge_mhz", dict(lbl), s["band_edge"]),
        ("plc_channel_gap_carriers", {**lbl, "profile": REG_PROFILE.key}, s["gaps"]),
    ]
    return samples, len(cap["carriers"]) > 0  # empty tone map (no access) -> not ok


# ----- console log ------------------------------------------------------------
# One line per event, no timestamp (the journal / `docker logs -t` add one). Automated
# file management is logged only when something was removed; recurring
# problems only when they start and when they clear (see _condition).
def log(msg: str) -> None:
    sys.stderr.write(msg.rstrip() + "\n")
    sys.stderr.flush()


def _nm(mac: str) -> str:
    """An adapter as named in the log: its label, else its MAC."""
    m = valid_mac(mac)
    return load_aliases().get(m, "") or (m or str(mac)[:40])


def _link(anchor: str, peer: str) -> str:
    return f"{_nm(anchor)} → {_nm(peer)}"


_conditions: dict = {}           # key -> {"count": n} while a recurring problem lasts
_conditions_lock = threading.Lock()


def _loopback_only(bind: str) -> bool:
    """True if the servers listen only on this host (so nothing else can reach them)."""
    if bind.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(bind.strip("[]")).is_loopback
    except ValueError:              # "" (all interfaces) or a host name
        return False


def _condition(key: str, bad: bool, started: str = "", cleared: str = "") -> None:
    """Log a recurring problem once when it starts and once when it clears (`cleared`
    may use {n}, the number of failed attempts), not on every repeat."""
    with _conditions_lock:
        st = _conditions.get(key)
        if bad:
            if st is None:
                _conditions[key] = {"count": 1}
                log(started)
            else:
                st["count"] += 1
        elif st is not None:
            del _conditions[key]
            log(cleared.format(n=st["count"]))


# ----- input validation, file privacy, data lock ---------------------------
_MAC_RE = re.compile(r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}")


def valid_mac(mac) -> str | None:
    """The MAC in canonical form (upper case, colon-separated), or None if `mac` isn't
    exactly six colon-separated hex pairs. Every MAC from a request or a file goes
    through this before it reaches a path, a glob or a command line."""
    if isinstance(mac, str) and _MAC_RE.fullmatch(mac):
        return mac.upper()
    return None


def apply_file_privacy() -> None:
    """In a container (or with PLC_PRIVATE_FILES=1) everything the app writes is
    owner-only; otherwise files follow the process umask."""
    if PRIVATE_FILES:
        os.umask(0o077)


def inside(path: str, base: str) -> bool:
    """True if `path` resolves to somewhere under `base` (symlinks followed)."""
    base_r = os.path.realpath(base)
    return os.path.realpath(path).startswith(base_r + os.sep)


_data_tlock = threading.RLock()
_data_hold = {"depth": 0, "fh": None}


@contextlib.contextmanager
def data_lock():
    """Held while an import applies, around every retire/prune pass and while labels or an
    analysis are saved, so none of them runs against a half-applied import. The outermost hold also takes a file
    lock, so the command-line import and a running service exclude each other.
    Re-entrant within a thread."""
    with _data_tlock:
        if _data_hold["depth"] == 0 and fcntl is not None:
            try:
                os.makedirs(DATA_DIR, exist_ok=True)
                fh = open(os.path.join(DATA_DIR, ".lock"), "a")
                fcntl.flock(fh, fcntl.LOCK_EX)
                _data_hold["fh"] = fh
            except OSError:
                _data_hold["fh"] = None
        _data_hold["depth"] += 1
        try:
            yield
        finally:
            _data_hold["depth"] -= 1
            if _data_hold["depth"] == 0 and _data_hold["fh"] is not None:
                fh, _data_hold["fh"] = _data_hold["fh"], None
                try:
                    fcntl.flock(fh, fcntl.LOCK_UN)
                finally:
                    fh.close()


# ----- tone-map capture persistence (shared by slow poller + web UI) ------
def _slug(mac: str) -> str:
    m = valid_mac(mac)
    if m is None:
        raise ValueError(f"not a MAC address: {mac!r}")
    return m.replace(":", "")


def _unslug(slug: str) -> str:
    return ":".join(slug[i:i + 2] for i in range(0, len(slug), 2)) if len(slug) == 12 else slug


def write_tonemap_csv(cap: dict, path: str) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["carrier", "freq_mhz", "s0", "s1", "s2", "s3", "s4", "s5", "bits_mean"])
        for c in cap["carriers"]:
            w.writerow([c["carrier"], c["freq_mhz"], *c["slots"], c["bits_mean"]])


def _pair_slug(anchor: str, peer: str) -> str:
    return f"{_slug(anchor)}_{_slug(peer)}"


_TS_FMT = "%Y%m%dT%H%M%SZ"


def _capture_name(anchor: str, peer: str, ts: str, origin: str) -> str:
    # <anchorslug>_<peerslug>-<ts>-<origin>.csv; CAPTURE_NAME_RE reads it back
    if origin not in ("auto", "manual"):
        raise ValueError(f"capture origin must be auto or manual, not {origin!r}")
    return f"{_pair_slug(anchor, peer)}-{ts}-{origin}.csv"


CAPTURE_NAME_RE = re.compile(r"([0-9A-F]{12})_([0-9A-F]{12})-(\d{8}T\d{6}Z)-(auto|manual)\.csv")


def _parse_capture_name(name: str) -> dict | None:
    """Split a capture file name; None unless it is exactly the canonical form."""
    m = CAPTURE_NAME_RE.fullmatch(os.path.basename(name))
    if not m:
        return None
    return {"anchor": _unslug(m.group(1)), "peer": _unslug(m.group(2)),
            "ts": m.group(3), "origin": m.group(4)}


def _cap_dt(name: str):
    p = _parse_capture_name(name)
    if not p:
        return None
    try:
        return _dt.datetime.strptime(p["ts"], _TS_FMT).replace(tzinfo=_dt.timezone.utc)
    except ValueError:
        return None


def list_captures(anchor: str, peer: str) -> list[str]:
    """Stored captures of the link anchor->peer, as seen from `anchor` ([] for anything
    that isn't a pair of valid MACs)."""
    if not (valid_mac(anchor) and valid_mac(peer)):
        return []
    return sorted(f for f in glob.glob(os.path.join(CAPTURE_DIR, f"{_pair_slug(anchor, peer)}-*.csv"))
                  if _parse_capture_name(f) and inside(f, CAPTURE_DIR))


def _prune_captures(anchor: str, peer: str) -> int:
    """Trim one link to its newest CAPTURE_KEEP captures (part of a retention pass)."""
    removed = 0
    if CAPTURE_KEEP > 0:
        with data_lock():
            for f in list_captures(anchor, peer)[:-CAPTURE_KEEP]:
                try:
                    os.remove(f)
                    removed += 1
                except OSError:
                    pass
    return removed


def housekeep_auto() -> int:
    """Delete scheduled (auto) captures older than CAPTURE_MAX_AGE_H to keep the
    service lean -- long-term trends live in Prometheus. Manual captures are left alone
    here (only the per-link cap applies to them). Returns how many were removed."""
    if CAPTURE_MAX_AGE_H <= 0:
        return 0
    cutoff = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=CAPTURE_MAX_AGE_H)
    removed = 0
    with data_lock():
        for f in glob.glob(os.path.join(CAPTURE_DIR, "*.csv")):
            p = _parse_capture_name(f)
            if p and p["origin"] == "auto":
                dt = _cap_dt(f)
                if dt and dt < cutoff:
                    try:
                        os.remove(f)
                        removed += 1
                    except OSError:
                        pass
    return removed


RETENTION_INTERVAL = 3600          # seconds of uptime between retention passes
_retention = {"last_at": None, "last": None, "next_at": None}


def retention_pass(why: str) -> dict:
    """Apply every retention rule in one batch and log one line if anything went:
    scheduled captures past the age limit, each link over its capture cap, and daily
    analyses beyond the number kept. Runs at startup, then every RETENTION_INTERVAL
    seconds of uptime, straight after each daily analysis (so an analysis never
    loses the oldest captures of its window to retention), and after an import."""
    out = {"captures_age": 0, "captures_cap": 0, "analyses": 0, "capped": []}
    with data_lock():
        out["captures_age"] = housekeep_auto()
        pairs = {(p["anchor"], p["peer"]) for p in map(_parse_capture_name,
                 glob.glob(os.path.join(CAPTURE_DIR, "*.csv"))) if p}
        for a, b in sorted(pairs):
            n = _prune_captures(a, b)
            if n:
                out["captures_cap"] += n
                out["capped"].append(_link(a, b))
        gone = []
        if ANALYSIS_KEEP > 0:
            import shutil
            adir = os.path.join(DATA_DIR, "analysis")
            dates = sorted(os.path.basename(f)[:10] for f in glob.glob(os.path.join(adir, "????-??-??.json")))
            for date in dates[:-ANALYSIS_KEEP]:
                try:
                    os.remove(os.path.join(adir, date + ".json"))
                    gone.append(date)
                except OSError:
                    pass
                shutil.rmtree(os.path.join(adir, date), ignore_errors=True)
        out["analyses"] = len(gone)
    parts = []
    if out["captures_age"]:
        parts.append(f"{out['captures_age']} scheduled capture(s) older than {CAPTURE_MAX_AGE_H:g} h")
    if out["captures_cap"]:
        parts.append(f"{out['captures_cap']} over the {CAPTURE_KEEP}-per-link cap ({', '.join(out['capped'])})")
    if gone:
        parts.append(f"daily analyses {', '.join(gone)} (keeping the newest {ANALYSIS_KEEP})")
    if parts:
        log(f"retention ({why}): removed " + "; ".join(parts))
    _retention.update(last_at=time.time(), last=out["captures_age"] + out["captures_cap"] + out["analyses"])
    return out


def retire_all() -> dict:
    """Run every retention rule now (after an import)."""
    return retention_pass("after the import")


def _retention_loop() -> None:
    """A retention pass at startup, then every RETENTION_INTERVAL seconds of uptime."""
    nxt = time.monotonic()
    while True:
        _retention["next_at"] = time.time() + max(0.0, nxt - time.monotonic())
        time.sleep(max(0.0, nxt - time.monotonic()))
        try:
            retention_pass("at startup" if _retention["last_at"] is None else "hourly")
        except Exception as e:
            log(f"retention pass failed: {e.__class__.__name__}: {e}")
        nxt += RETENTION_INTERVAL


def retire_captures(anchor: str, peer: str, keep: int | None = None,
                    days: float | None = None, via: str = "") -> dict:
    """Prune one link's stored captures: keep only the most recent `keep`, and/or
    drop any older than `days` days. Returns how many were removed."""
    if not (valid_mac(anchor) and valid_mac(peer)):
        return {"ok": False, "error": "anchor and peer must be MAC addresses", "removed": 0}
    caps = list_captures(anchor, peer)
    remove: set[str] = set()
    if keep is not None and keep >= 0:
        remove |= set(caps if keep == 0 else caps[:-keep])
    if days is not None and days >= 0:
        cutoff = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)
        for f in caps:
            dt = _cap_dt(f)
            if dt and dt < cutoff:
                remove.add(f)
    removed = 0
    with data_lock():
        for f in remove:
            try:
                os.remove(f)
                removed += 1
            except OSError:
                pass
    what = ("deleted all captures of" if keep == 0 and days is None else
            "retired captures of") 
    rule = "" if keep == 0 and days is None else (
        (f" (keep newest {keep})" if keep is not None else "") + (f" (keep last {days:g} days)" if days is not None else ""))
    log(f"{via + ': ' if via else ''}{what} {_link(anchor, peer)}{rule}: removed {removed}")
    return {"ok": True, "anchor": anchor.upper(), "peer": peer.upper(),
            "removed": removed, "remaining": len(list_captures(anchor, peer))}


# ----- adapter labels -----------------------------------------------------
# labels.json holds each adapter's labels and since when (labels.py has the rules).
# aliases.json holds just the current ones: it's what versions before 0.2.0 read, and what
# is used when there's no labels.json yet.
ALIAS_MAX = 60


def clean_alias(alias) -> str:
    """An alias as stored: printable text only, trimmed, at most ALIAS_MAX characters."""
    return "".join(ch for ch in str(alias or "") if ch.isprintable()).strip()[:ALIAS_MAX]


def load_labels() -> dict:
    """{MAC: [{"from", "label"}, ...]}; see labels.py."""
    try:
        with open(LABELS_FILE, encoding="utf-8") as fh:
            return {valid_mac(k): labels.check(v, clean_alias) for k, v in json.load(fh).items() if valid_mac(k)}
    except FileNotFoundError:
        pass
    except Exception as e:
        _condition("labels", True, f"{LABELS_FILE} can't be read ({e.__class__.__name__}: {e}); "
                   "using the current labels only")
    try:
        with open(ALIAS_FILE, encoding="utf-8") as fh:
            return {valid_mac(k): [{"from": None, "label": v}] for k, v in json.load(fh).items()
                    if isinstance(v, str) and v and valid_mac(k)}
    except Exception:
        return {}


def load_aliases() -> dict:
    """Current labels only: {MAC: label}."""
    return labels.current(load_labels())


def _store_labels(new: dict) -> None:
    write_json_atomic(LABELS_FILE, new)
    write_json_atomic(ALIAS_FILE, labels.current(new))


def change_labels(actions: list[dict], preview: bool = False) -> dict:
    """Apply changes to the labels, all or nothing (labels.apply). Raises ValueError with a
    message for the person who asked. Each action's time is `at`, a wall-clock time in the
    display zone (YYYY-MM-DDTHH:MM).
    Returns what shows a different label afterwards: {"captures", "analyses"}."""
    if not isinstance(actions, list) or not 1 <= len(actions) <= 1000:
        raise ValueError("expected a list of changes")
    done = []
    for a in actions:
        if not isinstance(a, dict) or a.get("do") not in ("set", "edit", "remove"):
            raise ValueError("unknown change")
        mac = valid_mac(a.get("mac"))
        if not mac:
            raise ValueError(f"not a MAC address: {str(a.get('mac'))[:40]!r}")
        d = {"do": a["do"], "mac": mac}
        if a["do"] != "remove":
            if not isinstance(a.get("label"), str):
                raise ValueError(f"{mac}: no label given")
            d["label"] = clean_alias(a["label"])
        if a["do"] in ("edit", "remove"):
            if a.get("entry") is not None and not isinstance(a.get("entry"), str):
                raise ValueError("unknown entry")
            d["entry"] = a.get("entry")
        if a.get("at") is not None:
            try:
                t = _dt.datetime.strptime(str(a["at"])[:16], "%Y-%m-%dT%H:%M")
            except ValueError:
                raise ValueError("the date and time aren't complete") from None
            d["at"] = t.replace(tzinfo=TZ).astimezone(_dt.timezone.utc)
        done.append(d)
    with data_lock():
        old = load_labels()
        new = labels.apply(old, done, _dt.datetime.now(_dt.timezone.utc), fmt_time)
        effect = _relabelled(old, new)
        if not preview:
            _store_labels(new)
    return effect


def _relabelled(old: dict, new: dict) -> dict:
    """How many captures and daily analyses show a different label after a change."""
    changed = {m for m in set(old) | set(new) if old.get(m) != new.get(m)}
    n = {"captures": 0, "analyses": 0}
    differs = lambda m, t: m in changed and labels.label_at(old, m, t) != labels.label_at(new, m, t)  # noqa: E731
    for f in glob.glob(os.path.join(CAPTURE_DIR, "*.csv")):
        p, t = _parse_capture_name(f), _cap_dt(f)
        if p and t and (differs(p["anchor"], t) or differs(p["peer"], t)):
            n["captures"] += 1
    for f in glob.glob(os.path.join(DATA_DIR, "analysis", "????-??-??.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                r = json.load(fh)
            t = _dt.datetime.fromisoformat(r["generated_utc"].replace("Z", "+00:00"))
            if any(differs(m, t) for ln in r["links"] for m in (ln["anchor"], ln["peer"])):
                n["analyses"] += 1
        except Exception:
            continue                  # older format or removed meanwhile
    return n


def labels_payload(entries: list[dict] | None) -> list[dict]:
    """One adapter's labels for the UI, with their times in the display zone."""
    out = []
    for e in entries or []:
        t = labels.parse_time(e["from"]) if e["from"] else None
        out.append({"from": e["from"], "label": e["label"], "text": fmt_time(t) if t else "",
                    "local": t.astimezone(TZ).strftime("%Y-%m-%dT%H:%M") if t else ""})
    return out


def save_alias(mac: str, alias: str) -> dict:
    return save_aliases({mac: alias})


def save_aliases(changes: dict) -> dict:
    """Set (or, with an empty value, clear) several labels in one write, from now on. An
    adapter's first label covers everything recorded so far as well, unless another adapter
    has had it. Raises ValueError (nothing written) if any key isn't a MAC address or two
    adapters would share a label."""
    bad = [str(k)[:40] for k in changes if not valid_mac(k)]
    if bad:
        raise ValueError(f"not a MAC address: {', '.join(map(repr, bad))}")
    if len(changes) > 1000:
        raise ValueError("too many aliases in one request")
    todo = {valid_mac(m): clean_alias(a) for m, a in changes.items()}
    with data_lock():
        old, now = load_labels(), _dt.datetime.now(_dt.timezone.utc)
        acts = [{"do": "set", "mac": m, "label": a,
                 "at": now if m in old or labels.used_by_another(old, m, a) else None}
                for m, a in todo.items() if a != labels.label_at(old, m)]
        if acts:
            _store_labels(labels.apply(old, acts, now, fmt_time))
    return load_aliases()


def write_json_atomic(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, sort_keys=True)
    os.replace(tmp, path)


# ----- tone-map decoder cross-check ---------------------------------------
# The collector reads tone maps with the patched `plctone` (VS_TONE_MAP_CHAR, the
# anchor's TX map toward a peer). A mis-framed decode of that reply once numbered
# every carrier 44 too high (see plctone-patch/README.md). This check re-reads the
# same link with upstream `int6ktone` (VS_RX_TONE_MAP_CHAR at the PEER for the
# anchor -- the same anchor->peer direction, decoded by different code) and
# compares them cell by cell. int6ktone is only valid for carriers 0..1153 (its
# fixed 577-byte slot buffer), which covers every amateur band below 30 MHz.
XCHECK_CARRIERS = 1154
XCHECK_MAX_SHIFT = 60
XCHECK_MIN_MATCH = 0.90   # back-to-back reads can differ a little as maps adapt
XCHECK_RETRY = 120        # after a failed or skipped check, try again this soon (s)


def _int6k_slots(text: str) -> list[list[int]]:
    rows = []
    for ln in text.splitlines():
        t = ln.split()
        if len(t) == 7 and t[0].isdigit():
            rows.append([int(v) for v in t[1:]])
    return rows


def tonemap_xcheck(anchor: str, peer: str) -> dict:
    """Compare plctone (anchor->peer) with int6ktone (receive map at peer from anchor)."""
    res: dict = {"anchor": anchor, "peer": peer, "at": time.time(), "ok": False,
                 "match": None, "shift": None, "cells": 0, "error": None}
    try:
        with _mme_locks["tonemap"]:          # both reads back to back, nothing in between
            av2 = [c["slots"] for c in plctone_parse.parse(run_cmd([PLCTONE, "-i", IFACE, anchor, peer]))["carriers"]]
            rx = _int6k_slots(run_cmd([INT6KTONE, "-i", IFACE, peer, anchor]))
    except Exception as e:
        res["error"] = f"{e.__class__.__name__}: {e}"
        return res
    n = min(len(av2), len(rx), XCHECK_CARRIERS)
    if n < 200:
        res["error"] = f"too few carriers to compare (plctone {len(av2)}, int6ktone {len(rx)})"
        return res
    def matches(k: int) -> int:   # av2 carrier i+k compared with rx carrier i
        lo, hi = max(0, -k), min(n, len(av2) - k)
        return sum(1 for i in range(lo, hi) for a, b in zip(av2[i + k], rx[i]) if a == b)
    best = max(range(-XCHECK_MAX_SHIFT, XCHECK_MAX_SHIFT + 1), key=matches)
    cells = n * len(rx[0])
    res.update(cells=cells, shift=best, match=round(matches(0) / cells, 4))
    res["ok"] = best == 0 and res["match"] >= XCHECK_MIN_MATCH
    if best == 44:
        res["error"] = "plctone numbers carriers 44 too high -- it is built with the pre-fix av2-carriers.patch"
    elif best != 0:
        res["error"] = f"plctone carriers are offset by {best:+d} relative to the receive map"
    elif not res["ok"]:
        res["error"] = f"only {res['match']:.0%} of cells agree (retrying in {XCHECK_RETRY}s)"
    return res


def poll_xcheck() -> None:
    with _lock:
        local = _discovered["local"]
        stations = list(_discovered["stations"])
    peers = TARGETS or stations
    if not local or not peers:
        return
    peer = peers[_xcheck["next"] % len(peers)]
    _xcheck["next"] += 1
    prev = _xcheck["result"]
    res = tonemap_xcheck(local, peer)
    _xcheck["result"] = res
    # Published every time, so a check that couldn't run replaces the previous result
    # instead of leaving it on show: ok=0, ran=0, and no match ratio or shift.
    lbl = {"anchor": local, "peer": peer}
    ran = res["match"] is not None
    samples = [("plc_tonemap_xcheck_ok", dict(lbl), 1.0 if res["ok"] else 0.0),
               ("plc_tonemap_xcheck_ran", dict(lbl), 1.0 if ran else 0.0),
               ("plc_tonemap_xcheck_timestamp_seconds", dict(lbl), res["at"])]
    if ran:
        samples += [("plc_tonemap_xcheck_match_ratio", dict(lbl), res["match"]),
                    ("plc_tonemap_xcheck_shift_carriers", dict(lbl), float(res["shift"]))]
    _set("xcheck", samples)
    if prev is None or prev.get("ok") != res["ok"] or not res["ok"]:
        if res["ok"]:
            sys.stderr.write(f"tone-map decoder cross-check PASS: {local}->{peer}, "
                             f"{res['match']:.1%} of {res['cells']} cells identical, shift 0\n")
        else:
            sys.stderr.write(f"WARNING: tone-map decoder cross-check FAILED for {local}->{peer}: "
                             f"{res['error']}\n")
        sys.stderr.flush()


def _xcheck_loop() -> None:
    # XCHECK_INTERVAL is re-read every few seconds (it can be changed from the UI)
    while True:
        iv = XCHECK_INTERVAL
        if iv > 0 and time.time() >= _xcheck["next_at"]:
            try:
                poll_xcheck()
            except Exception:
                pass
            r = _xcheck["result"]
            _xcheck["next_at"] = time.time() + (iv if (r and r["ok"]) else min(XCHECK_RETRY, iv))
        time.sleep(2)


def _repeats(path: str, prev: str | None) -> str | None:
    """The time of the previous capture, if this one equals it in every carrier and slot:
    the adapters hadn't updated the tone map, so it isn't a new measurement."""
    try:
        if prev and _read_text(path) == _read_text(prev):
            t = _cap_dt(prev)
            return fmt_time(t) if t else None
    except OSError:                     # removed meanwhile
        pass
    return None


def capture_tonemap(anchor: str, peer: str, origin: str = "manual") -> dict:
    """Run plctone addressed to `anchor` for its tone map toward `peer`, persist the
    per-carrier CSV (tagged `origin`: 'auto' for the poller, 'manual' for the UI),
    return a summary. anchor == the local adapter is the proven path; a remote
    anchor is relayed over the powerline (the caller surfaces ok=False on failure)."""
    a, p = valid_mac(anchor), valid_mac(peer)
    if not (a and p):
        return {"ok": False, "anchor": str(anchor or "")[:40], "peer": str(peer or "")[:40],
                "error": "anchor and peer must be MAC addresses"}
    with _lock:      # only adapters on the network now: never a MAC that came from a file
        present = {m.upper() for m in _discovered["stations"]} | (
            {_discovered["local"].upper()} if _discovered["local"] else set())
    if a not in present or p not in present:
        return {"ok": False, "anchor": a, "peer": p, "error": "adapter not on the network now"}
    if a == p:
        return {"ok": False, "anchor": a, "peer": p, "error": "anchor and peer are the same adapter"}
    anchor, peer = a, p
    t0 = time.time()
    cap = plctone_parse.parse(run_cmd([PLCTONE, "-i", IFACE, anchor, peer]))
    if not cap["carriers"]:
        st = _cmd_stats.get(os.path.basename(PLCTONE), {})
        err = st.get("last_error") if (st.get("last_error_at") or 0) >= t0 else None
        return {"ok": False, "anchor": anchor.upper(), "peer": peer.upper(),
                "error": err or "no carriers in plctone's reply"}
    os.makedirs(CAPTURE_DIR, exist_ok=True)
    ts = _dt.datetime.now(_dt.timezone.utc).strftime(_TS_FMT)
    path = os.path.join(CAPTURE_DIR, _capture_name(anchor, peer, ts, origin))
    prev = next((f for f in reversed(list_captures(anchor, peer)) if f != path), None)
    write_tonemap_csv(cap, path)        # the per-link cap is applied by the retention pass
    if origin == "auto":
        global _last_auto_capture
        _last_auto_capture = time.time()
    return {"ok": True, "anchor": anchor.upper(), "peer": peer.upper(),
            "captured_at": ts, "origin": origin, "repeats": _repeats(path, prev),
            **tonemap_summary(cap)}


def _capture_summary(path: str) -> dict:
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        active = [float(r["bits_mean"]) for r in rows if float(r["bits_mean"]) > 0]
        freqs = [float(r["freq_mhz"]) for r in rows if float(r["bits_mean"]) > 0]
        return {"active": len(active),
                "mean_bits": round(sum(active) / len(active), 2) if active else 0,
                "band_edge": round(max(freqs), 2) if freqs else 0,
                "last_capture": (_parse_capture_name(path) or {}).get("ts", "")}
    except Exception:
        return {}


def _known_adapters() -> list[str]:
    """Every adapter MAC we know: local vantage, discovered stations, and any MAC
    (anchor or peer) appearing in a stored capture filename."""
    with _lock:
        local = _discovered["local"]
        stations = [m.upper() for m in _discovered["stations"]]
    ordered = ([local.upper()] if local else []) + stations
    seen = set(ordered)
    for f in glob.glob(os.path.join(CAPTURE_DIR, "*.csv")):
        p = _parse_capture_name(f)
        if not p:
            continue
        for mac in (p["anchor"], p["peer"]):
            if mac not in seen:
                seen.add(mac)
                ordered.append(mac)
    return ordered


def all_capture_sets() -> list[dict]:
    """Every stored capture set (anchor->peer pair), independent of the current
    anchor, with auto/manual counts so the user can tell scheduled captures from
    ones they took."""
    hist = load_labels()
    groups: dict[tuple, list] = {}
    for f in glob.glob(os.path.join(CAPTURE_DIR, "*.csv")):
        p = _parse_capture_name(f)
        if not p:
            continue
        groups.setdefault((p["anchor"], p["peer"]), []).append((f, p["origin"]))
    out = []
    for (anchor, peer), items in groups.items():
        items.sort(key=lambda t: os.path.basename(t[0]))
        paths = [f for f, _ in items]
        auto = sum(1 for _, o in items if o == "auto")
        manual = sum(1 for _, o in items if o == "manual")
        try:
            size = sum(os.path.getsize(f) for f in paths)
        except OSError:
            size = 0
        out.append({
            "anchor": anchor, "peer": peer,
            # as of the newest capture, like the graphs
            "anchor_alias": labels.label_at(hist, anchor, _cap_dt(paths[-1])),
            "peer_alias": labels.label_at(hist, peer, _cap_dt(paths[-1])),
            "captures": len(items), "auto": auto, "manual": manual,
            "bytes": size,
            "oldest": _cap_stamp(paths[0]), "newest": _cap_stamp(paths[-1]),
        })
    out.sort(key=lambda r: (r["anchor"], r["peer"]))
    return out


def _xcheck_status() -> dict | None:
    r = _xcheck["result"]
    if XCHECK_INTERVAL <= 0:
        return {"state": "off"}
    if r is None:
        return {"state": "pending"}
    return {"state": "ok" if r["ok"] else ("error" if r["match"] is None else "fail"),
            "match": r["match"], "shift": r["shift"], "anchor": r["anchor"], "peer": r["peer"],
            "age_s": int(time.time() - r["at"]), "error": r["error"]}


def server_status() -> dict:
    """Host/runtime state for the UI's status panel."""
    import shutil
    import socket
    host = socket.gethostname()
    ip = None
    try:                               # the single egress-interface IP (no packets sent; works offline)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        if ip and ip.startswith("127."):
            ip = None
    except Exception:
        ip = None
    try:
        disk_free = shutil.disk_usage(DATA_DIR if os.path.isdir(DATA_DIR) else ".").free
    except Exception:
        disk_free = None
    rss = None
    try:
        with open("/proc/self/statm") as fh:
            rss = int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except Exception:
        pass
    files = glob.glob(os.path.join(CAPTURE_DIR, "*.csv"))
    total = 0
    for f in files:
        try:
            total += os.path.getsize(f)
        except OSError:
            pass
    with _lock:
        health = list(_buckets["health"])
    poll_age = {lab.get("source"): int(time.time() - val)
                for name, lab, val in health if name == "plc_last_poll_timestamp_seconds"}
    return {
        "host": host, "ip": ip, "web_port": WEB_PORT, "metrics_port": METRICS_PORT,
        "version": _VERSION_STR,
        "server_time": fmt_time(_dt.datetime.now(_dt.timezone.utc), "%Y-%m-%d %H:%M:%S %Z"),
        "time_zone": {"setting": TZ_SETTING, "name": TZ_NAME},
        "uptime_s": int(time.time() - _start), "rss_bytes": rss, "disk_free_bytes": disk_free,
        "iface": IFACE, "scrape_interval": FAST, "spectral_interval": SLOW,
        "last_auto_age": int(time.time() - _last_auto_capture) if _last_auto_capture else None,
        "adapters": len(_known_adapters()), "captures_total": len(files),
        "captures_bytes": total, "poll_age": poll_age,
        "decoder_check": _xcheck_status(),
        "reg_profile": {"key": REG_PROFILE.key, "name": REG_PROFILE.name},
        "reverse_captures": REVERSE_CAPTURES,
        "analysis_time": ANALYSIS_TIME,
        "retention": {"interval": RETENTION_INTERVAL,
                      "last_age": int(time.time() - _retention["last_at"]) if _retention["last_at"] else None,
                      "last_removed": _retention["last"],
                      "next_in": int(_retention["next_at"] - time.time()) if _retention["next_at"] else None},
        **_extra_status(),
    }


def _extra_status() -> dict:
    """Command health, Prometheus activity, analysis runs, software, adapters."""
    import platform
    import shutil
    now = time.time()
    age = lambda t: int(now - t) if t else None   # noqa: E731
    cmds = {}
    for tool in (PLCSTAT, PLCTONE, INT6KTONE):
        st = dict(_cmd_stats.get(os.path.basename(tool), {"ok": 0, "fail": 0, "no_tonemap": 0, "timeout": 0, "busy": 0,
                                                           "last_ok": None, "last_error": None,
                                                           "last_error_at": None}))
        st["last_ok_age"] = age(st.pop("last_ok"))
        st["last_error_age"] = age(st.pop("last_error_at"))
        st["path"] = shutil.which(tool)
        cmds[os.path.basename(tool)] = st
    sw = {"python": platform.python_version()}
    try:
        from importlib.metadata import version
        for pkg in ("numpy", "matplotlib"):
            try:
                sw[pkg] = version(pkg)
            except Exception:
                sw[pkg] = None
    except Exception:
        pass
    aliases = load_aliases()
    adapters = []
    for mac in _known_adapters():
        i = _adapter_info.get(mac, {})
        adapters.append({"mac": mac, "alias": aliases.get(mac, ""), "role": i.get("role"),
                         "location": i.get("location"), "chipset": i.get("chipset"),
                         "firmware": i.get("firmware"), "last_seen_age": age(i.get("last_seen"))})
    analysis = None
    daily = sys.modules.get("daily")
    if daily is not None and getattr(daily, "_backend", None) is not None:
        st = dict(daily._state)
        hist = daily.history(daily.out_dir(), daily._tz())
        analysis = {"running": st.get("running"), "trigger": st.get("trigger"), "error": st.get("error"),
                    "last_run_age": age(st.get("finished")),
                    "duration_s": round(st["finished"] - st["started"], 1)
                    if st.get("finished") and st.get("started") and st["finished"] >= st["started"] else None,
                    "pairs": st.get("pairs"), "stored": len(hist),
                    "stored_bytes": sum(h["bytes"] for h in hist),
                    "next_scheduled": daily._next_scheduled()}
    return {"commands": cmds, "software": sw, "adapter_info": adapters, "links": link_stats(), "analysis_run": analysis,
            "prometheus": {"scrapes": _scrapes["count"], "last_age": age(_scrapes["last"]),
                           "client": _scrapes["client"]},
            "settings_file": SETTINGS_FILE}


def _cap_stamp(path: str) -> str:
    dt = _cap_dt(path)
    return fmt_time(dt) if dt else ""


_rates_cache: dict[str, dict] = {}   # anchor -> {at, good_at, ok, rates:{mac:{tx,rx}}}
_RATES_TTL = 15.0


def anchor_rates(anchor: str) -> dict:
    """PHY rates from `anchor`'s topology view, as {at, good_at, ok, rates}. Topology
    is addressed to the anchor (no address for local) with a short timeout. Both
    success and failure are cached for _RATES_TTL so the UI's frequent polls never
    block repeatedly; on a failed refresh the last good rates are kept and flagged
    not-ok -- the adapter may be asleep or off the line since the last good read."""
    key = valid_mac(anchor)
    now = time.time()
    with _lock:
        local = _discovered["local"]
        present = {m.upper() for m in _discovered["stations"]} | ({local.upper()} if local else set())
    if key is None or key not in present:      # only adapters on the network reach a command line
        return {"at": now, "good_at": None, "rates": {}, "ok": False}
    anchor = key
    hit = _rates_cache.get(key)
    if hit and now - hit["at"] < _RATES_TTL:
        return hit
    cmd = [PLCSTAT, "-i", IFACE, "-t"]
    if not (local and key == local.upper()):
        cmd.append(anchor)                      # address a remote anchor explicitly
    rates: dict = {}
    ok = False
    try:
        members = topology_parse.parse(run_cmd(cmd, timeout=RATES_TIMEOUT))["members"]
        if members:
            rates = {m["mac"]: {"tx": m["tx_phy_mbps"], "rx": m["rx_phy_mbps"]} for m in members}
            ok = True
    except Exception:
        ok = False
    if ok:
        entry = {"at": now, "good_at": now, "rates": rates, "ok": True}
    elif hit:                                   # keep last good rates, just mark stale
        entry = {"at": now, "good_at": hit.get("good_at"), "rates": hit.get("rates", {}), "ok": False}
    else:
        entry = {"at": now, "good_at": None, "rates": {}, "ok": False}
    _rates_cache[key] = entry
    return entry


def ui_state(anchor: str | None = None) -> dict:
    """UI payload: the adapter list (for the menus and the Configure page) and, for the
    chosen anchor, a per-link summary toward every other adapter. The anchor
    defaults to the local adapter; a non-local anchor is flagged `remote_anchor`."""
    hist = load_labels()
    aliases = labels.current(hist)
    now = time.time()
    with _lock:
        local = _discovered["local"]
    local_u = local.upper() if local else None
    adapters = _known_adapters()
    anchor = valid_mac(anchor) or local_u or (adapters[0] if adapters else None)
    with _lock:
        present = {m.upper() for m in _discovered["stations"]} | ({local_u} if local_u else set())
    adapter_list = [{"mac": m, "alias": aliases.get(m, ""), "local": m == local_u, "present": m in present,
                     "labels": labels_payload(hist.get(m))}
                    for m in adapters]
    rentry = anchor_rates(anchor) if anchor else None
    rates = rentry["rates"] if rentry else {}
    links = []
    if anchor:
        for m in adapters:
            if m == anchor:
                continue
            caps = list_captures(anchor, m)
            r = rates.get(m, {})
            row = {"mac": m, "alias": aliases.get(m, ""), "captures": len(caps),
                   "tx_mbps": r.get("tx"), "rx_mbps": r.get("rx"), "bytes": 0}
            if caps:
                row.update(_capture_summary(caps[-1]))
                row["oldest"] = _cap_stamp(caps[0])
                row["newest"] = _cap_stamp(caps[-1])
                try:
                    row["bytes"] = sum(os.path.getsize(f) for f in caps)
                except OSError:
                    pass
            links.append(row)
    return {"anchor": anchor, "local": local_u, "remote_anchor": bool(anchor and anchor != local_u),
            "rates_stale": bool(rentry and not rentry["ok"]),
            "rates_age": int(now - rentry["good_at"]) if rentry and rentry.get("good_at") else None,
            "adapters": adapter_list, "links": links, "zone": TZ_NAME,
            "now_local": _dt.datetime.now(TZ).strftime("%Y-%m-%dT%H:%M"),
            "capture_sets": all_capture_sets(),
            "auto": {"enabled": SLOW > 0, "interval": SLOW, "local": local_u,
                     "max_age_h": CAPTURE_MAX_AGE_H, "keep": CAPTURE_KEEP,
                     "reverse": REVERSE_CAPTURES}}


def map_state(mesh: bool = False) -> dict:
    """The View page's network map: every adapter on the network now, plus past
    adapters that still have stored captures, and the links between them.

    Links from the local adapter use the PHY rates the topology poll already has.
    With `mesh`, every other present adapter is also asked for its view (plcstat -t
    addressed to it, relayed over the powerline; cached _RATES_TTL like the anchor's
    rates), giving the rates between every pair. Pairs with stored captures but no
    current rate are listed as history-only links. A rate a->b is taken from a's own
    view (its TX) where available, else from b's (its RX)."""
    aliases = load_aliases()
    now = time.time()
    with _lock:
        local = _discovered["local"].upper() if _discovered["local"] else None
        stations = [m.upper() for m in _discovered["stations"]]
    present = ([local] if local else []) + stations
    newest: dict[str, str] = {}
    captured: set[tuple[str, str]] = set()
    for f in glob.glob(os.path.join(CAPTURE_DIR, "*.csv")):
        p = _parse_capture_name(f)
        if not p:
            continue
        a, b = p["anchor"], p["peer"]
        captured.add(tuple(sorted((a, b))))
        for mac in (a, b):
            if p["ts"] > newest.get(mac, ""):
                newest[mac] = p["ts"]
    past = sorted(set(newest) - set(present))

    def stamp(ts):
        try:
            return fmt_time(_dt.datetime.strptime(ts, _TS_FMT).replace(tzinfo=_dt.timezone.utc))
        except (ValueError, TypeError):
            return None

    nodes = []
    for mac in present + past:
        i = _adapter_info.get(mac, {})
        seen = i.get("last_seen")
        nodes.append({"mac": mac, "alias": aliases.get(mac, ""), "local": mac == local,
                      "present": mac in present, "role": i.get("role") if mac in present else None,
                      "chipset": i.get("chipset"), "firmware": i.get("firmware"),
                      "last_seen_age": int(now - seen) if seen else None,
                      "last_capture": stamp(newest.get(mac))})
    rate: dict[tuple[str, str], tuple[int, int]] = {}    # (a, b) -> (Mbps a->b, priority)

    def put(a, b, v, prio):
        if v is not None and (rate.get((a, b)) is None or prio > rate[(a, b)][1]):
            rate[(a, b)] = (v, prio)

    if local:
        for m in stations:
            i = _adapter_info.get(m, {})
            put(local, m, i.get("tx"), 2)
            put(m, local, i.get("rx"), 1)
    stale = []
    if mesh:
        for s_ in stations:
            r = anchor_rates(s_)
            if not r.get("ok"):
                stale.append(s_)
            for m, v in (r.get("rates") or {}).items():
                m = m.upper()
                if m == s_ or m not in present:
                    continue
                put(s_, m, v.get("tx"), 2)
                put(m, s_, v.get("rx"), 1)
    pairs = {tuple(sorted(k)) for k in rate} | {p for p in captured if p[0] in present + past and p[1] in present + past}
    edges = []
    for a, b in sorted(pairs):
        if local in (a, b) and b == local:      # keep the local adapter as end a
            a, b = b, a
        ab, ba = rate.get((a, b), (None,))[0], rate.get((b, a), (None,))[0]
        edges.append({"a": a, "b": b, "ab": ab, "ba": ba,
                      "current": ab is not None or ba is not None,
                      "captured": tuple(sorted((a, b))) in captured})
    return {"nodes": nodes, "edges": edges, "local": local, "mesh": mesh, "stale": stale}


# ----- collector self / health metrics -----------------------------------
def _collector_info() -> dict:
    import platform
    return {"version": VERSION, "commit": _COMMIT or "unknown", "arch": platform.machine() or "unknown",
            "python": platform.python_version(), "container": "yes" if IN_CONTAINER else "no"}


_COLLECTOR_INFO = _collector_info()


def self_metrics() -> list[tuple[str, dict, float]]:
    out: list[tuple[str, dict, float]] = [("plc_up", {}, 1.0),
                                          ("plc_collector_uptime_seconds", {}, time.time() - _start),
                                          ("plc_collector_info", _COLLECTOR_INFO, 1.0)]
    try:
        with open("/proc/self/stat") as fh:
            f = fh.read().split()
        clk = os.sysconf("SC_CLK_TCK")
        out.append(("plc_collector_cpu_seconds_total", {}, (int(f[13]) + int(f[14])) / clk))
        with open("/proc/self/statm") as fh:
            rss_pages = int(fh.read().split()[1])
        out.append(("plc_collector_resident_memory_bytes", {}, rss_pages * os.sysconf("SC_PAGE_SIZE")))
        out.append(("plc_collector_open_fds", {}, float(len(os.listdir("/proc/self/fd")))))
    except Exception:
        pass  # non-Linux or restricted /proc; skip process stats
    return out


def _health(source: str, ok: bool, dur: float) -> list[tuple[str, dict, float]]:
    s = [("plc_poll_ok", {"source": source}, 1.0 if ok else 0.0),
         ("plc_poll_duration_seconds", {"source": source}, round(dur, 4))]
    if ok:
        s.append(("plc_last_poll_timestamp_seconds", {"source": source}, time.time()))
    return s


# ----- command runner + pollers ------------------------------------------
# open-plc-utils reads EVERY HomePlug frame arriving on the interface and accepts a
# reply on message type alone -- it never checks which device sent it, or which peer
# or slot it describes. Two concurrent requests of the same kind (e.g. two plctone
# runs) can therefore take each other's replies and silently mix data. So the
# collector runs at most one command per family at a time. Families whose replies
# have different message types can't be confused, so they get separate locks.
# Re-entrant, so a caller can hold a family across several commands.
_mme_locks = {"tonemap": threading.RLock(), "plcstat": threading.RLock()}


def _mme_family(tool: str) -> str | None:
    if tool in (PLCTONE, INT6KTONE):
        return "tonemap"
    if tool == PLCSTAT:
        return "plcstat"
    return None


def release_memory() -> None:
    """Hand freed heap memory back to the OS after a memory-heavy job (a graph render,
    a daily analysis, an export). glibc otherwise keeps it in per-thread arenas, so the
    resident size ratchets up to the high-water mark of the biggest jobs and stays."""
    if _malloc_trim is not None:
        try:
            _malloc_trim(0)
        except Exception:
            pass


class QuietHTTPServer(ThreadingHTTPServer):
    """A ThreadingHTTPServer that doesn't print a traceback when a client simply goes
    away (browsers open spare connections and close them unused); any other error in
    a request is logged as one line."""
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError)):
            return
        sys.stderr.write(f"request from {client_address[0]} failed: {exc.__class__.__name__}: {exc}\n")
        sys.stderr.flush()


# Per-tool command health, for the UI's Status page: counts since start, last error.
_cmd_stats: dict = {}


def _cmd_note(tool: str, outcome: str, err: str | None = None) -> None:
    st = _cmd_stats.setdefault(os.path.basename(tool), {"ok": 0, "fail": 0, "no_tonemap": 0, "timeout": 0, "busy": 0,
                                                        "last_ok": None, "last_error": None,
                                                        "last_error_at": None})
    st[outcome] += 1
    if outcome == "ok":
        st["last_ok"] = time.time()
    else:
        st["last_error"] = (err or outcome)[:200]
        st["last_error_at"] = time.time()


def _run(args: list[str], t: float) -> str:
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=t)
    except subprocess.TimeoutExpired:
        _cmd_note(args[0], "timeout", f"no reply within {t}s")
        raise
    except OSError as e:                       # not installed / not executable
        _cmd_note(args[0], "fail", f"{e.__class__.__name__}: {e}")
        raise
    if r.returncode == 0:
        _cmd_note(args[0], "ok")
    else:
        first = (r.stderr or r.stdout or "").strip().splitlines()
        # The adapter answered but had no tone map in that slot (VS_TONE_MAP_CHAR.CNF
        # status 0x02, "Bad TMSLOT"), e.g. while the link's tone maps are re-negotiated.
        # Counted apart from real failures; the next capture normally works.
        outcome = "no_tonemap" if "Bad TMSLOT" in (r.stderr or "") else "fail"
        _cmd_note(args[0], outcome, f"exit {r.returncode}" + (f": {first[0]}" if first else ""))
    return r.stdout


def run_cmd(args: list[str], timeout: float | None = None) -> str:
    t = timeout or CMD_TIMEOUT
    lock = _mme_locks.get(_mme_family(args[0]))
    if lock is None:
        return _run(args, t)
    if not lock.acquire(timeout=t):
        msg = f"another request of this kind still running after {t}s"
        _cmd_note(args[0], "busy", msg)
        raise TimeoutError(f"{os.path.basename(args[0])}: {msg}")
    try:
        return _run(args, t)
    finally:
        lock.release()


def poll_fast() -> None:
    health: list[tuple[str, dict, float]] = []
    t0 = time.time()
    try:
        text = run_cmd([PLCSTAT, "-i", IFACE, "-t"])
        cap = topology_parse.parse(text)
        topo, local, stations = _topology_from(cap)
        names = load_aliases()
        for n, labels, _v in topo:       # the label rides on the info series only
            if n == "plc_station_info":
                labels["alias"] = names.get(labels["mac"].upper(), labels["mac"])
        _set("topology", topo)
        now = time.time()
        for m in cap["members"]:
            _adapter_info[m["mac"]] = {"role": m["role"], "location": m["location"],
                                       "chipset": m["chipset"], "firmware": m["firmware"],
                                       "last_seen": now,
                                       # PHY rates between the local adapter and this one
                                       "tx": m["tx_phy_mbps"], "rx": m["rx_phy_mbps"]}
        with _lock:
            before = (_discovered["local"], set(_discovered["stations"]))
            _discovered["local"] = local
            _discovered["stations"] = stations
        # a working query always returns the local (LOC) adapter; its absence means
        # no raw-L2 access (not root / no CAP_NET_RAW) or the wrong interface
        health += _health("topology", local is not None, time.time() - t0)
        _condition("topology", local is None,
                   f"topology poll finds no local adapter on {IFACE} (no raw access, or the wrong interface?)",
                   "topology poll working again")
        if local is not None:
            _log_topology(before, local, set(stations))
    except Exception as e:
        health += _health("topology", False, time.time() - t0)
        _condition("topology", True, f"topology poll failing: {e.__class__.__name__}: {e}",
                   "topology poll working again")
        local = _discovered.get("local")
    t1 = time.time()
    try:
        tx = run_cmd([PLCSTAT, "-i", IFACE, "-d", "tx", "-s", "CSMA-ALL"])
        rx = run_cmd([PLCSTAT, "-i", IFACE, "-d", "rx", "-s", "CSMA-ALL"])
        samples, ok = build_linkstats(tx + "\n" + rx, local, _COUNTERS)
        _set("linkstats", samples)
        why = "no TX/RX statistics in plcstat's reply"
    except Exception as e:
        ok, why = False, f"{e.__class__.__name__}: {e}"
    health += _health("linkstats", ok, time.time() - t1)
    _condition("linkstats", not ok, f"link statistics poll failing: {why}",
               "link statistics poll working again")
    with _lock:
        existing = [s for s in _buckets["health"] if s[1].get("source") not in ("topology", "linkstats")]
        _buckets["health"] = existing + health


# ----- per-link link statistics ---------------------------------------------
# The same counters as CSMA-ALL, for the local adapter's link with one remote adapter.
# The Status page shows them in full, /metrics the block totals. Kept in memory only: an
# hour of samples, so the page can show recent errors as well as the totals since the
# adapter last reset them.
LINK_INTERVAL = 60               # s between reads of each link
LINK_KEEP_S = 3600
LINK_RECENT_S = 900              # the "recent" window
LINK_MIN_PBS = 200               # fewer blocks than this say little about the error rate
_links: dict[str, list] = {}     # remote MAC -> [(unix time, counters)], oldest first
_links_lock = threading.Lock()


def _link_counters(text: str) -> dict | None:
    """Physical-block counters from a CSMA-PEER reply: [pass, fail] for each direction, and
    per mains-cycle interval on receive. None if the reply holds no statistics."""
    cap = linkstats_parse.parse(text)
    if not (cap["tx"] and cap["rx"]):
        return None
    return {"tx": [cap["tx"]["pbs_pass"], cap["tx"]["pbs_fail"]],
            "rx": [cap["rx"]["pbs_pass"], cap["rx"]["pbs_fail"]],
            "slots": [[r["pbs_pass"], r["pbs_fail"]] for r in cap["rx_intervals"]],
            "rates": [r["phy_rate_mbps"] for r in cap["rx_intervals"]]}


def _pairs(c: dict) -> list:
    return [c["tx"], c["rx"], *c["slots"]]


def _link_sample(mac: str, now: float, c: dict) -> None:
    with _links_lock:
        h = _links.setdefault(mac, [])
        if h:
            old = _pairs(h[-1][1])
            new = _pairs(c)
            if len(old) != len(new) or any(n < o for a, b in zip(new, old) for n, o in zip(a, b)):
                h.clear()        # the adapter reset them (rejoined or restarted): start again
        h.append((now, c))
        while now - h[0][0] > LINK_KEEP_S:
            h.pop(0)


def poll_links() -> None:
    with _lock:
        local, stations = _discovered["local"], [m.upper() for m in _discovered["stations"]]
    peers = [m for m in stations if not TARGETS or m in TARGETS]
    with _links_lock:
        for m in set(_links) - set(peers):      # left the network
            del _links[m]
    if not local:
        _set("links", [])
        return
    for mac in peers:
        try:
            c = _link_counters(run_cmd([PLCSTAT, "-i", IFACE, "-d", "both", "-s", "CSMA-PEER", "-p", mac]))
            why = "no TX/RX statistics in plcstat's reply"
        except Exception as e:
            c, why = None, f"{e.__class__.__name__}: {e}"
        if c:
            _link_sample(mac, time.time(), c)
        _condition(f"link:{mac}", c is None, f"link statistics for {_nm(mac)} failing: {why}",
                   f"link statistics for {_nm(mac)} working again")
    _set("links", _link_metrics(time.time()))


def _link_metrics(now: float) -> list[tuple[str, dict, float]]:
    """Block totals for each link: four series per remote adapter. The slot detail stays
    on the Status page. A link that can't be read drops out rather than flat-lining."""
    with _links_lock:
        last = {m: h[-1] for m, h in _links.items() if h}
    return [(f"plc_link_{d}_pbs_{k}_total", {"mac": m}, c[d][i])
            for m, (t, c) in sorted(last.items()) if now - t < 3 * LINK_INTERVAL
            for d in ("tx", "rx") for i, k in enumerate(("pass", "fail"))]


def _errors(p: list) -> dict:
    n = p[0] + p[1]
    return {"pbs": n, "bytes": p[0] * 512, "err": round(p[1] / n, 4) if n >= LINK_MIN_PBS else None}


def link_stats() -> list[dict]:
    """Each link's block errors: totals since the adapter's last reset, and over the last
    LINK_RECENT_S (or as long as there are samples for)."""
    aliases = load_aliases()
    with _links_lock:
        snap = {m: list(h) for m, h in _links.items()}
    out = []
    for mac, h in sorted(snap.items()):
        if not h:
            continue
        t, cur = h[-1]
        base_t, base = next((x for x in reversed(h) if t - x[0] >= LINK_RECENT_S), h[0])
        delta = [[a - b for a, b in zip(n, o)] for n, o in zip(_pairs(cur), _pairs(base))]
        view = lambda ps: {"tx": _errors(ps[0]), "rx": _errors(ps[1]),       # noqa: E731
                           "slots": [_errors(p) for p in ps[2:]]}
        out.append({"mac": mac, "alias": aliases.get(mac, ""), "age": int(time.time() - t),
                    "recent_s": int(t - base_t), "recent": view(delta) if t > base_t else None,
                    "total": view(_pairs(cur)), "rates": cur["rates"]})
    return out


_topology_seen = {"logged": False}


def _log_topology(before: tuple, local: str, stations: set) -> None:
    """Log the network on first sight, then adapters joining and leaving."""
    old_local, old_stations = before
    if not _topology_seen["logged"]:
        _topology_seen["logged"] = True
        log(f"powerline network: local {_nm(local)}; "
            + (f"stations {', '.join(sorted(map(_nm, stations)))}" if stations else "no other stations"))
        return
    if old_local and old_local.upper() != local.upper():
        log(f"local adapter changed: {_nm(old_local)} → {_nm(local)}")
    for m in sorted(stations - old_stations):
        log(f"adapter joined the network: {_nm(m)}")
    for m in sorted(old_stations - stations):
        log(f"adapter left the network: {_nm(m)}")


def poll_slow() -> None:
    with _lock:
        local = _discovered["local"]
        stations = list(_discovered["stations"])
    peers = TARGETS or stations
    samples: list[tuple[str, dict, float]] = []
    t0 = time.time()
    ok = bool(peers)  # nothing to poll (no discovery / no targets) is not success
    def scheduled(a: str, b: str) -> dict:
        try:
            res = capture_tonemap(a, b, origin="auto")
        except Exception as e:
            res = {"ok": False, "error": f"{e.__class__.__name__}: {e}"}
        _condition(f"capture:{a}>{b}", not res.get("ok"),
                   f"scheduled capture of {_link(a, b)} failing: {res.get('error') or 'no result'}",
                   f"scheduled capture of {_link(a, b)} recovered (after {{n}} failed attempt(s))")
        return res

    for peer in peers:
        res = scheduled(local, peer)                     # local-anchored, scheduled
        if res.get("ok"):
            samples += _tonemap_samples(peer, res)
        else:
            ok = False
        if REVERSE_CAPTURES:
            # reverse direction (peer -> local), stored for the daily analysis only: the
            # metrics stay forward-only so their series don't change meaning. A failed
            # reverse read (remote anchor, relayed) doesn't fail the poll.
            scheduled(peer, local)
    _set("tonemap", samples)
    with _lock:
        existing = [s for s in _buckets["health"] if s[1].get("source") != "tonemap"]
        _buckets["health"] = existing + _health("tonemap", ok, time.time() - t0)


def _tonemap_samples(peer: str, s: dict) -> list[tuple[str, dict, float]]:
    lbl = {"peer": peer}
    return [
        ("plc_active_carriers", dict(lbl), s["active"]),
        ("plc_mean_bits_per_carrier", dict(lbl), s["mean_bits"]),
        ("plc_band_edge_mhz", dict(lbl), s["band_edge"]),
        ("plc_channel_gap_carriers", {**lbl, "profile": REG_PROFILE.key}, s["gaps"]),
    ]


def _refresh_tonemap_metrics() -> None:
    """After a profile switch, recompute the tone-map metrics from each link's latest
    stored capture, so /metrics doesn't keep serving the old profile's gap count."""
    with _lock:
        local = _discovered["local"]
        peers = sorted({lab["peer"] for name, lab, _ in _buckets["tonemap"] if "peer" in lab})
    samples = []
    for peer in peers:
        caps = list_captures(local, peer) if local else []
        if not caps:
            continue
        try:
            with open(caps[-1], encoding="utf-8", newline="") as fh:
                rows = list(csv.DictReader(fh))
            cap = {"carriers": [{"freq_mhz": float(r["freq_mhz"]), "bits_mean": float(r["bits_mean"])}
                                for r in rows]}
            samples += _tonemap_samples(peer, tonemap_summary(cap))
        except Exception:
            pass
    _set("tonemap", samples)


def _loop(fn, interval: int) -> None:
    """Run fn every interval seconds. fn handles and logs its own expected failures;
    anything that still escapes is logged here, once when it starts and once when it
    clears, so the loop never dies or fails unseen."""
    name = fn.__name__
    while True:
        try:
            fn()
            _condition(f"loop:{name}", False, cleared=name + " running normally again (after {n} failed round(s))")
        except Exception as e:
            _condition(f"loop:{name}", True, f"{name} failed unexpectedly: {e.__class__.__name__}: {e}")
        time.sleep(interval)


def _slow_loop() -> None:
    """Scheduled tone-map captures. SLOW is re-read every few seconds so a change
    from the UI takes effect without a restart; 0 = on-demand only."""
    last = 0.0
    while True:
        if SLOW > 0 and time.time() - last >= SLOW:
            last = time.time()
            try:
                poll_slow()
                _condition("poll_slow", False, cleared="scheduled capture round working again")
            except Exception as e:
                _condition("poll_slow", True, f"scheduled capture round failed: {e.__class__.__name__}: {e}")
        time.sleep(2)


# ----- HTTP ---------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def do_GET(self):
        if self.path.rstrip("/") in ("", "/healthz"):
            body = b"pln-monitor collector: /metrics\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0].rstrip("/") == "/metrics":
            with _lock:
                samples = [s for b in _buckets.values() for s in b]
            samples += self_metrics()
            body = render(samples).encode("utf-8")
            _scrapes.update(count=_scrapes["count"] + 1, last=time.time(), client=self.client_address[0])
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)


def _startup_banner() -> None:
    """Echo the resolved configuration to stderr at startup so the effective
    settings (and which ones fell back to defaults) are visible in `docker logs`."""
    rows = [
        ("PLC_IFACE", IFACE),
        ("PLC_ADAPTERS", ",".join(TARGETS) if TARGETS else "auto"),
        ("PLC_METRICS_PORT", METRICS_PORT),
        ("PLC_WEB_PORT", WEB_PORT),
        ("PLC_SCRAPE_INTERVAL", FAST),
        ("PLC_CMD_TIMEOUT", CMD_TIMEOUT),
        ("PLC_RATES_TIMEOUT", RATES_TIMEOUT),
        ("PLC_DATA_DIR", DATA_DIR),
        ("PLC_PLCSTAT", PLCSTAT),
        ("PLC_PLCTONE", PLCTONE),
        ("PLC_INT6KTONE", INT6KTONE),
        ("PLC_BIND", BIND or "all interfaces"),
        ("PLC_UI_TOKEN", "set" if UI_TOKEN else "not set (UI import off)"),
        ("PLC_IMPORT_MAX_MB", IMPORT_MAX_MB),
        ("PLC_PRIVATE_FILES", ("on" if PRIVATE_FILES else "off") + (" (container)" if IN_CONTAINER else "")),
    ]
    tags = {"default": "  (default)", "ui": "  (set in UI)", "env": "  (environment)"}
    w = sys.stderr
    w.write(f"==== pln-monitor collector {_VERSION_STR} ====\n")
    for name, val in rows:
        tag = "" if name in os.environ else "  (default)"
        w.write(f"  {name:<21} = {val}{tag}\n")
    w.write("  -- runtime settings (the UI can change them; PLC_* values here are starting values) --\n")
    for key, spec in SETTINGS_SPEC.items():
        val = _display(key, _effective(key)[0])
        if key == "reg_profile":
            val = f"{REG_PROFILE.key} ({REG_PROFILE.name})"
        elif key == "time_zone" and val == "host":
            val = f"host ({TZ_NAME})"
        elif isinstance(val, bool):
            val = "on" if val else "off"
        tag = tags[_settings_source[key]]
        if _settings_source[key] == "ui" and spec[0] in os.environ:
            env_val = _display(key, _fallback(key)[0])
            if env_val != _display(key, _effective(key)[0]):
                tag = f"  (set in UI; the environment's {env_val if env_val != '' else '(off)'} is not in force)"
        w.write(f"  {spec[0]:<21} = {val if val != '' else '(off)'}{tag}\n")
    for msg in dict.fromkeys(_settings_warnings):
        w.write(f"  WARNING: {msg}\n")
    if not UI_TOKEN and not _loopback_only(BIND):
        w.write("  WARNING: PLC_UI_TOKEN is not set and the web UI is reachable from the network: "
                "anything that can reach its port can change settings and delete captures and "
                "analyses. Set a token, or restrict the port (README, Security).\n")
    spectral = "on-demand" if SLOW == 0 else f"every {SLOW}s"
    auto_keep = f"{CAPTURE_MAX_AGE_H:g}h" if CAPTURE_MAX_AGE_H > 0 else "forever"
    w.write(f"  metrics  -> :{METRICS_PORT}/metrics\n")
    w.write(f"  web UI   -> :{WEB_PORT}/\n")
    w.write(f"  capture  -> spectral {spectral}; auto-captures kept {auto_keep}, "
            f"max {CAPTURE_KEEP}/link\n")
    w.write("=" * 46 + "\n")
    w.flush()


def serve() -> None:
    if not IFACE:
        sys.stderr.write("pln-monitor: PLC_IFACE is not set. Set it to the host network interface "
                         "your powerline adapter is connected to (e.g. eth0, or a bridge such as br0); "
                         "`ip link` lists them.\n")
        sys.exit(2)
    apply_file_privacy()
    global _COUNTERS
    _COUNTERS = _CounterGuard(COUNTERS_FILE)

    def _stop(signum, frame):         # docker stop: keep the counter offsets, then exit
        if _COUNTERS is not None:
            _COUNTERS.save()
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, _stop)
    _startup_banner()                 # echo effective config first (visible in docker logs)
    poll_fast()                       # prime discovery + fast metrics before serving
    if _discovered["local"] is None:
        sys.stderr.write(f"WARNING: no adapters visible on {IFACE} -- check the interface and "
                         f"that this runs as root or with CAP_NET_RAW (raw L2 access).\n")
    threading.Thread(target=_loop, args=(poll_fast, FAST), daemon=True).start()
    threading.Thread(target=_loop, args=(poll_links, LINK_INTERVAL), daemon=True).start()
    # both loops always run and idle while their interval is 0, so the UI can turn them on
    threading.Thread(target=_slow_loop, daemon=True).start()
    threading.Thread(target=_retention_loop, daemon=True, name="retention").start()
    threading.Thread(target=_xcheck_loop, daemon=True).start()
    try:                              # web UI runs in-process; needs matplotlib + plot_tonemap
        sys.path.insert(0, _WEB_DIR)
        import webui
        webui.start(WEB_PORT, sys.modules[__name__])
        sys.stderr.write(f"pln-monitor web UI on :{WEB_PORT}/\n")
    except Exception as e:
        sys.stderr.write(f"web UI unavailable ({e.__class__.__name__}: {e}); metrics still served\n")
    try:                              # daily analysis scheduler; needs numpy + matplotlib
        sys.path.insert(0, _ANALYSIS_DIR)
        import daily
        daily.start(sys.modules[__name__])
    except Exception as e:
        sys.stderr.write(f"daily analysis unavailable ({e.__class__.__name__}: {e})\n")
    httpd = QuietHTTPServer((BIND, METRICS_PORT), Handler)
    sys.stderr.write("pln-monitor ready; serving metrics + web UI\n")
    sys.stderr.flush()
    httpd.serve_forever()


# ----- offline sample renderer (test / sanity) ---------------------------
def render_samples(dirpath: str) -> str:
    samples: list[tuple[str, dict, float]] = []
    local = None
    topo_file = os.path.join(dirpath, "topology.txt")
    if os.path.exists(topo_file):
        topo, local, _ = build_topology(_read_text(topo_file))
        samples += topo
    ls_file = os.path.join(dirpath, "linkstats.txt")
    if os.path.exists(ls_file):
        s, _ = build_linkstats(_read_text(ls_file), local)
        samples += s
    for tm in sorted(glob.glob(os.path.join(dirpath, "tonemap-*.txt"))):
        m = re.search(r"-[0-9A-Fa-f]{4}-([0-9A-Fa-f]{4})", os.path.basename(tm))
        peer = m.group(1).upper() if m else "UNKNOWN"
        s, _ = build_tonemap(_read_text(tm), peer)
        samples += s
    samples += self_metrics()
    return render(samples)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="pln-monitor collector")
    ap.add_argument("--render-samples", metavar="DIR",
                    help="build and print /metrics once from sample captures in DIR, then exit")
    args = ap.parse_args(argv)
    if args.render_samples:
        sys.stdout.write(render_samples(args.render_samples))
        return 0
    serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
