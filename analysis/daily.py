#!/usr/bin/env python3
"""pln-monitor daily analysis.

Once a day (at the configured time, in the display zone) and on demand from the UI,
analyse the last 24 h of stored tone-map captures for every link and write one JSON
result, plus a small waterfall chart per link, under DATA_DIR/analysis/ (the newest
PLC_ANALYSIS_KEEP results are kept):

    analysis/2026-11-12.json
    analysis/2026-11-12/<anchor>_<peer>.png

Per link it reports, in hedged plain language:
  * regulatory notches   whether each band the active profile expects to be
                         notched is dark, reduced, or still loaded
  * unexplained gaps     carriers dead in most captures where the profile
                         expects none, with any known service they overlap
  * switch-offs          sharp, time-limited dead blocks; tested against the
                         profile's broadcast bands with a shifted-band control
                         (EN 50561-1 dynamic broadcast exclusion)
  * margin               how often carriers flip between live and dead
  * day vs night         loading per band, where it differs
  * mains-cycle slots    whether one part of the mains cycle carries less than
                         the rest: how much, on which bands, how steadily, at
                         what time of day, and on which links
  * stale captures       captures identical to the one before, which hold no
                         new measurement
  * path vs noise        only when the reverse direction is captured too:
                         weak both ways = wiring path; one way = receiver noise
and, across all links, which regulatory profile best matches the notches the
firmware actually applies.

A tone map is the receiver's bit-loading decision, not a spectrum measurement,
so findings say "consistent with", never "caused by".

Runs inside the collector process (collector.serve() calls start(backend));
`backend` is the live collector module. Needs numpy + matplotlib.
Offline:  daily.py CAPTURES_DIR [--profile KEY] [--out DIR] [--end ISO]
"""
from __future__ import annotations

import argparse
import csv
import datetime as _dt
import glob
import json
import os
import re
import shutil
import sys
import threading
import time

import numpy as np

WINDOW_H = 24
MIN_CAPTURES = 12            # ~1 h of 5-minute captures: below this, a reduced summary
DEFAULT_KEEP = 30            # analysis results kept (the collector's PLC_ANALYSIS_KEEP overrides)
CARRIERS_PER_MHZ = 40.96
GROUP = 4                    # tone maps vary in groups of 4 carriers (~98 kHz)
DAY_HOURS = range(7, 17)     # local hours in the configured time zone
NIGHT_HOURS = list(range(19, 24)) + list(range(0, 5))
SLOTS = 6                    # AV2 tone-map slots, numbered 0-5 as in the capture files
SLOT_WEAK = 0.85             # a slot is weak when it typically carries less than this of the link's median slot (slot_stats)
SLOT_STEADY = 0.15           # middle-half spread of that ratio below which the loss counts as steady
SLOT_SWING = 0.15            # change between times of day worth reporting
SLOT_BLOCK_H = 4             # time-of-day blocks (hours, in the display zone)
SLOT_BLOCK_MIN = 6           # captures a block needs
UTC = _dt.timezone.utc

# Findings are stored as a message key plus values ("msg", "p") and turned into
# text when displayed (render_result), so times can follow the configured time
# zone and, later, the text can be translated. Values named "hours" are lists of
# [start, end] UTC ISO times, formatted in the display zone.
MESSAGES = {
    "no_carriers": "No carriers loaded in this window.",
    "reduced": "Reduced summary: only {n} capture(s) in the window (a full summary needs {min}), so switch-offs, "
               "margin and day/night aren't assessed. Gaps here are from too few captures to tell steady from passing.",
    "overview": "{n} captures; typically {active} active carriers, mean {bits} bits/carrier, band edge {edge} MHz.",
    "notches": "Regulatory notches ({profile}): {dark} dark, of {total} assessable.",
    "notches_reduced": "Regulatory notches ({profile}): {dark} dark, {nred} reduced but not dark ({reduced} of "
                       "neighbouring loading), of {total} assessable.",
    "notch_loaded": "Loaded close to the neighbouring level inside bands the profile expects notched: {bands}. "
                    "Either the firmware applies a different mask (see the profile match) or the notch isn't working.",
    "gaps": "Persistent gaps the profile doesn't explain: {gaps}{more}. Consistent with steady local noise, or a "
            "notch outside this profile.",
    "switch_cluster": "Time-limited switch-offs cluster in broadcast bands ({inw} of carriers there vs {ctl} in "
                      "shifted bands): consistent with dynamic broadcast exclusion, or strong stations raising the noise.",
    "switch_off": "Switch-off {band} ({overlaps}): {n} of {total} captures, {hours}.",
    "dead_block": "Intermittent dead block {band}{overlaps}: {n} of {total} captures, {hours}. Consistent with "
                  "interference that comes and goes.",
    "margin_warn": "Marginal link: {any} of carriers switched between live and dead at least once ({step} per "
                   "capture on average).",
    "margin_note": "Some margin concerns: {any} of carriers switched between live and dead at least once ({step} "
                   "per capture on average).",
    "margin_info": "Stable link: {any} of carriers switched between live and dead at least once ({step} per "
                   "capture on average).",
    "night_less": "{band} MHz carries {d} bits/carrier less at night ({night}) than by day ({day}). Consistent "
                  "with evening appliance noise or night-time shortwave propagation.",
    "night_more": "{band} MHz carries {d} bits/carrier more at night ({night}) than by day ({day}). Consistent "
                  "with evening appliance noise or night-time shortwave propagation.",
    "slot_weak": "Slot {slot} of the mains cycle typically carries {loss} less than the link's median slot, "
                 "{scope}. {spread} It costs the link about {cost} of its capacity. Consistent with a noise source, "
                 "or a load on the wiring, that acts at one part of the mains cycle.",
    "slot_swing": "Slot {slot} is weakest at {lo_when} ({lo} of the median slot) and strongest at {hi_when} ({hi}).",
    "slot_shared": "Slot {slot} is also weak on {others}: consistent with one source reaching several "
                   "adapters, or with similar devices near each: many power supplies act at the same point of the cycle.",
    "slot_only": "Slot {slot} isn't weak on {others}: consistent with a source on this link's own path or near its "
                 "receiver.",
    "slots_even": "Mains-cycle slots are balanced: the weakest (slot {slot}) carries {ratio} of the median slot.",
    "stale": "Captures identical to the one before: {n} of {total}, {hours}. The adapters hadn't updated the tone "
             "map in between, most likely because little traffic crossed the link, so those captures repeat an old "
             "measurement.",
    "stale_most": "Captures identical to the one before: {n} of {total}, {hours}. The adapters hadn't updated the "
                  "tone map in between, most likely because little traffic crossed the link. The findings here may "
                  "describe an earlier state, and steadiness can't be judged.",
    "path_loss": "Weak in both directions at {bands} MHz: consistent with loss on the wiring path (long or spliced "
                 "runs, junctions) rather than noise at either end.",
    "noise_near": "{band} MHz is worse into {rx} ({lo} vs {hi} bits): consistent with local noise near {rx}.",
}


def _f(level: str, msg: str, tag: str | None = None, **p) -> dict:
    d = {"level": level, "msg": msg, "p": p}
    if tag:
        d["tag"] = tag
    return d


def fmt_time(t, tz, fmt: str = "%Y-%m-%d %H:%M %Z") -> str:
    """A UTC datetime or ISO string, shown in the display zone."""
    if isinstance(t, str):
        t = _dt.datetime.fromisoformat(t.replace("Z", "+00:00"))
    return t.astimezone(tz).strftime(fmt)


def _fmt_hours(ranges, tz) -> str:
    if not ranges:
        return ""
    out = [fmt_time(a, tz, "%H:%M") if a == b else f"{fmt_time(a, tz, '%H:%M')}–{fmt_time(b, tz, '%H:%M')}"
           for a, b in ranges]
    return ", ".join(out) + " " + fmt_time(ranges[-1][1], tz, "%Z")


_MAC_TOKEN = re.compile(r"@((?:[0-9A-F]{2}:){5}[0-9A-F]{2})@")


def _token(mac: str) -> str:
    """An adapter inside a stored finding: replaced by its label when shown, so the text
    follows a later correction."""
    return f"@{mac}@"


def finding_text(f: dict, tz) -> str:
    if "msg" not in f:                         # results stored before findings were structured
        return f.get("text", "")
    p = dict(f.get("p", {}))
    if "hours" in p:
        p["hours"] = _fmt_hours(p["hours"], tz)
    try:
        return MESSAGES[f["msg"]].format(**p)
    except (KeyError, IndexError):
        return f["msg"]


def _show_labels(res: dict, tz, hist: dict) -> None:
    """Show each link's adapters by the labels they had when the result was made, and say
    where one changed within the hours it covers."""
    import labels
    t = _dt.datetime.fromisoformat(res["generated_utc"].replace("Z", "+00:00"))
    start = _dt.datetime.fromisoformat(res["window_utc"][0].replace("Z", "+00:00"))

    def show(mac, stored):
        return (labels.label_at(hist, mac, t) or mac) if mac in hist else stored or mac

    stored = {}
    for ln in res.get("links", []):
        stored.update({ln["anchor"]: ln.get("anchor_name"), ln["peer"]: ln.get("peer_name")})
    sub = lambda s: _MAC_TOKEN.sub(lambda m: show(m[1], stored.get(m[1])), s)      # noqa: E731
    for ln in res.get("links", []):
        ln["anchor_name"], ln["peer_name"] = (show(ln[k], ln.get(k + "_name")) for k in ("anchor", "peer"))
        ln["tags"] = [sub(x) for x in ln.get("tags", []) if isinstance(x, str)]
        notes = [f"{show(mac, None)} was labelled {old or mac} until {fmt_time(at, tz)}."
                 for mac in (ln["anchor"], ln["peer"]) for at, old, new in labels.changes(hist, mac, start, t)[-1:]]
        if notes:
            ln["label_note"] = " ".join(notes)
        for f in ln["findings"]:
            f["text"] = sub(f["text"])


def render_result(res: dict | None, tz, hist: dict | None = None) -> dict | None:
    """A stored result with its times, labels and finding texts rendered for display.
    `hist` is the adapters' labels (labels.py)."""
    if not res:
        return res
    res = json.loads(json.dumps(res))         # deep copy
    if "window_utc" in res:
        res["window"] = [fmt_time(t, tz) for t in res["window_utc"]]
        res["generated_at"] = fmt_time(res["generated_utc"], tz)
    for link in res.get("links", []):
        for f in link["findings"]:
            f["text"] = finding_text(f, tz)
    if "window_utc" in res:
        _show_labels(res, tz, hist or {})
    for link in res.get("links", []):
        if "headline_idx" in link:
            link["headline"] = link["findings"][link["headline_idx"]]["text"]
    return res


BANDS = [(1.8, 6), (6, 10), (10, 14), (14, 18), (18, 22), (22, 26), (26, 30),
         (30, 40), (40, 50), (50, 60), (60, 68)]

# Other services, used only to name what an unexplained gap or switch-off overlaps.
OTHER_SERVICES = [
    ("maritime mobile", [(4.0, 4.438), (6.2, 6.525), (8.1, 8.815), (12.23, 13.2), (16.36, 17.41),
                         (18.78, 18.9), (19.68, 20.01), (22.0, 22.855), (25.07, 25.21)]),
    ("aeronautical mobile (OR)", [(3.025, 3.155), (3.8, 3.95), (4.7, 4.75), (5.68, 5.73),
                                  (6.685, 6.765), (8.965, 9.04), (11.175, 11.275), (13.2, 13.26),
                                  (15.01, 15.1), (17.97, 18.03), (23.2, 23.35)]),
    ("ISM", [(6.765, 6.795), (13.553, 13.567), (26.957, 27.283), (40.66, 40.70)]),
    ("time signals", [(2.495, 2.505), (4.995, 5.005), (9.995, 10.005), (14.99, 15.01),
                      (19.99, 20.01), (24.99, 25.01)]),
    ("radio astronomy", [(13.36, 13.41), (25.55, 25.67), (37.5, 38.25)]),
    ("UK FM CB", [(27.60125, 27.99125)]),
    ("model control", [(34.995, 35.225), (40.665, 40.995)]),
    ("FM broadcast", [(87.5, 108.0)]),
]

_backend = None
_run_lock = threading.Lock()
_state = {"running": False, "started": None, "finished": None, "error": None, "trigger": None, "pairs": None}


# ----- small numeric helpers --------------------------------------------------
def _rolling(x: np.ndarray, w: int, q: float) -> np.ndarray:
    """Rolling q-quantile over a centred window of w samples (edges padded)."""
    from numpy.lib.stride_tricks import sliding_window_view
    h = w // 2
    xp = np.pad(x, h, mode="edge")
    return np.quantile(sliding_window_view(xp, w), q, axis=1)


def _runs(mask: np.ndarray) -> list[tuple[int, int]]:
    out, i, n = [], 0, len(mask)
    while i < n:
        if mask[i]:
            j = i
            while j + 1 < n and mask[j + 1]:
                j += 1
            out.append((i, j))
            i = j + 1
        else:
            i += 1
    return out


def _mask(freq: np.ndarray, bands, pad: float = 0.0, off: float = 0.0) -> np.ndarray:
    m = np.zeros(len(freq), bool)
    for lo, hi in bands:
        m |= (freq >= lo - pad + off) & (freq < hi + pad + off)
    return m


def _overlaps(lo: float, hi: float, profile) -> list[str]:
    names = []
    for b in profile.dynamic_watch:
        if b["lo"] < hi and lo < b["hi"]:
            names.append(f"{b['name']} {b['service']}")
    for svc, bands in OTHER_SERVICES:
        if any(a < hi and lo < b for a, b in bands):
            names.append(svc)
    return names


def _fmt_mhz(lo: float, hi: float) -> str:
    return f"{lo:.2f}–{hi:.2f} MHz"


def _iso(t: _dt.datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hours(times: list[_dt.datetime], step_s: float) -> list:
    """Compress capture times into [start, end] UTC ISO ranges (formatted for display later)."""
    if not times:
        return []
    times = sorted(times)
    ranges, start, prev = [], times[0], times[0]
    for t in times[1:]:
        if (t - prev).total_seconds() > 2.5 * step_s:
            ranges.append((start, prev))
            start = t
        prev = t
    ranges.append((start, prev))
    return [[_iso(a), _iso(b)] for a, b in ranges]


# ----- loading ----------------------------------------------------------------
def _read(path: str):
    """(freq, mean bits, slots) of one capture; slots is uint8[carrier, SLOTS]."""
    with open(path, newline="", encoding="utf-8") as fh:
        cols = next(csv.reader([fh.readline()]))
        want = [cols.index(c) for c in ["freq_mhz", "bits_mean"] + [f"s{i}" for i in range(SLOTS)]]
        a = np.loadtxt(fh, delimiter=",", usecols=want, ndmin=2)
    return a[:, 0], a[:, 1], a[:, 2:].astype(np.uint8)


def _parse_name(path: str):
    """anchor, peer, timestamp from <anchor>_<peer>-<ts>-<auto|manual>.csv"""
    stem = os.path.basename(path)[:-4]
    parts = stem.split("-")
    if len(parts) != 3 or "_" not in parts[0] or parts[2] not in ("auto", "manual"):
        return None
    a, p = parts[0].split("_", 1)
    try:
        ts = _dt.datetime.strptime(parts[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=_dt.timezone.utc)
    except ValueError:
        return None
    mac = lambda s: ":".join(s[i:i + 2] for i in range(0, 12, 2)) if len(s) == 12 else s  # noqa: E731
    return mac(a), mac(p), ts


def collect(captures_dir: str, end: _dt.datetime, hours: float = WINDOW_H) -> dict:
    """{(anchor, peer): [(ts, path), ...]} for captures in the window ending at `end`."""
    start = end - _dt.timedelta(hours=hours)
    links: dict = {}
    for f in glob.glob(os.path.join(captures_dir, "*.csv")):
        p = _parse_name(f)
        if p and start <= p[2] <= end:
            links.setdefault((p[0], p[1]), []).append((p[2], f))
    for v in links.values():
        v.sort()
    return links


def load_series(items) -> tuple[np.ndarray, np.ndarray, list, np.ndarray]:
    """Stack a link's captures into (freq, M[time, carrier], times, S[time, carrier, slot])."""
    data, times = [], []
    for ts, f in items:
        try:
            fr, b, sl = _read(f)
        except Exception:
            continue                  # vanished or mid-write: skip
        if len(b):
            data.append((fr, b, sl))
            times.append(ts)
    if not data:
        return np.array([]), np.zeros((0, 0)), [], np.zeros((0, 0, SLOTS), np.uint8)
    n = min(len(b) for _, b, _ in data)  # captures can differ in length
    return (data[0][0][:n], np.array([b[:n] for _, b, _ in data]), times,
            np.array([sl[:n] for _, _, sl in data]))


# ----- mains-cycle slots and stale captures ---------------------------------------
def _stale(S: np.ndarray) -> np.ndarray:
    """Which captures equal the one before in every carrier and slot. A tone map is only
    renewed while traffic flows, and a live link practically never repeats one exactly."""
    out = np.zeros(len(S), bool)
    if len(S) > 1:
        out[1:] = (S[1:] == S[:-1]).all(axis=(1, 2))
    return out


def _slot_ratios(bits: np.ndarray) -> np.ndarray:
    """Each slot's bits over the median slot's, row by row (NaN where nothing is loaded).
    Against the median, one or two weak slots don't shift the reference."""
    ref = np.median(bits, axis=1, keepdims=True)
    return np.divide(bits, ref, out=np.full(bits.shape, np.nan), where=ref > 0)


def slot_stats(freq, S, times, notch, tz=UTC) -> dict | None:
    """How evenly a link's bits spread over the mains-cycle slots. The adapters don't say
    where in the cycle a slot sits, so slots are only ever compared with each other."""
    total = S.sum(axis=1, dtype=np.int64).astype(float)              # [time, slot]
    R = _slot_ratios(total)
    ok = ~np.isnan(R).any(axis=1)
    if ok.sum() < MIN_CAPTURES:
        return None
    R, total = R[ok], total[ok]
    hrs = np.array([t.astimezone(tz).hour for t, k in zip(times, ok) if k])
    q1, med, q3 = np.quantile(R, [0.25, 0.5, 0.75], axis=0)
    blocks = []
    for h in range(0, 24, SLOT_BLOCK_H):
        m = (hrs >= h) & (hrs < h + SLOT_BLOCK_H)
        if m.sum() >= SLOT_BLOCK_MIN:
            blocks.append({"from": h, "to": h + SLOT_BLOCK_H, "captures": int(m.sum()),
                           "ratio": [round(float(x), 2) for x in np.median(R[m], axis=0)]})
    bands = []
    for lo, hi in BANDS:                  # bands too weak to compare slots in are left out
        m = (freq >= lo) & (freq < hi) & ~notch
        if not m.any():
            continue
        per = S[ok][:, m].mean(axis=(0, 1))
        ref = float(np.median(per))
        if ref >= 1.0:
            bands.append({"band": f"{lo:g}–{hi:g}", "ratio": [round(float(x / ref), 2) for x in per]})
    weak = []
    for i in np.argsort(med):
        if med[i] >= SLOT_WEAK or q3[i] >= 1.0:       # typically, not just now and then
            continue
        hit = [b["band"] for b in bands if b["ratio"][i] < SLOT_WEAK]
        # capacity lost against a link whose every slot matched the median one
        ref = np.median(total, axis=1)
        cost = float(np.median((ref - total[:, i]) / (ref * SLOTS)))
        weak.append({"slot": int(i), "bands": hit, "broadband": len(hit) >= max(2, 2 * len(bands) / 3),
                     "steady": bool(q3[i] - q1[i] < SLOT_STEADY), "cost": round(cost, 3)})
    return {"captures": int(ok.sum()), "ratio": [round(float(x), 2) for x in med],
            "spread": [[round(float(a), 2), round(float(b), 2)] for a, b in zip(q1, q3)],
            "blocks": blocks, "bands": bands, "weak": weak}


def _slot_findings(st: dict) -> list[dict]:
    if not st["weak"]:
        i = int(np.argmin(st["ratio"]))
        return [_f("info", "slots_even", slot=i, ratio=f"{st['ratio'][i]:.0%}")]
    out = []
    for w in st["weak"]:
        i = w["slot"]
        lo, hi = st["spread"][i]
        scope = ("across most of the spectrum" if w["broadband"] else
                 f"mainly at {', '.join(w['bands'])} MHz" if w["bands"] else "with no one band standing out")
        spread = (f"The loss is steady (usually {1 - hi:.0%}–{1 - lo:.0%})." if w["steady"] else
                  f"The loss varies from capture to capture (usually {1 - hi:.0%}–{1 - lo:.0%}).")
        out.append(_f("note", "slot_weak", f"weak mains-cycle slot {i}", slot=i, loss=f"{1 - st['ratio'][i]:.0%}",
                      scope=scope, spread=spread, cost=f"{w['cost']:.0%}"))
        if len(st["blocks"]) > 1:
            a = min(st["blocks"], key=lambda b: b["ratio"][i])
            b = max(st["blocks"], key=lambda b: b["ratio"][i])
            if b["ratio"][i] - a["ratio"][i] >= SLOT_SWING:
                when = lambda x: f"{x['from']:02d}:00–{x['to']:02d}:00"  # noqa: E731
                out.append(_f("info", "slot_swing", slot=i, lo_when=when(a), lo=f"{a['ratio'][i]:.0%}",
                              hi_when=when(b), hi=f"{b['ratio'][i]:.0%}"))
    return out


def compare_slots(links: list[dict]) -> None:
    """Add to each weak-slot finding whether the same slot is weak on the other links. A
    link's own reverse direction isn't "another link"."""
    for ln in links:
        out = []
        for f in ln["findings"]:
            out.append(f)
            if f["msg"] != "slot_weak":
                continue
            i, hit, miss = f["p"]["slot"], [], []
            for o in links:
                st = o["stats"].get("slots")
                if not st or {o["anchor"], o["peer"]} == {ln["anchor"], ln["peer"]}:
                    continue
                (hit if any(w["slot"] == i for w in st["weak"]) else miss).append(
                    f"{_token(o['anchor'])} → {_token(o['peer'])}")
            if hit:
                out.append(_f("info", "slot_shared", slot=i, others=", ".join(hit)))
            elif miss:
                out.append(_f("info", "slot_only", slot=i, others=", ".join(miss)))
        ln["findings"] = out


# ----- per-link analysis --------------------------------------------------------
def analyse_link(freq, M, times, profile, reverse=None, names=("A", "B"), tz=UTC,
                 slots=None) -> dict:
    """Findings for one direction of one link. `reverse` = (freq, M, times) of the
    opposite direction over the same window, if captured; `slots` the per-slot bits
    [time, carrier, slot]."""
    find: list[dict] = []
    full = len(times) >= MIN_CAPTURES       # time-series findings need a run of captures
    stats: dict = {"captures": len(times), "reduced": not full}
    med = np.median(M, axis=0)
    mean = M.mean(axis=0)
    live = med > 0
    if not live.any():
        return {"findings": [_f("warn", "no_carriers", "no carriers")],
                "stats": stats, "suppressed": None}
    start_f, edge_f = float(freq[live].min()), float(freq[live].max())
    inrange = (freq >= start_f) & (freq <= edge_f)
    base = _rolling(mean, 161, 0.75)          # neighbouring loading (~±2 MHz)
    alive = base >= 1.0
    notch_bands = [b for b in profile.bands if b.get("kind") == "notch"]
    notch = _mask(freq, [(b["lo"], b["hi"]) for b in notch_bands], profile.guard_mhz)
    stats.update(active_median=int((M > 0).sum(axis=1).mean()), mean_bits=round(float(mean[live].mean()), 2),
                 band_edge_mhz=round(edge_f, 2))
    if not full:
        find.append(_f("info", "reduced", n=len(times), min=MIN_CAPTURES))
    find.append(_f("info", "overview", n=len(times), active=stats["active_median"], bits=stats["mean_bits"],
                   edge=f"{edge_f:.1f}"))

    # -- captures that repeat the one before
    most = False
    if slots is not None and len(times) > 1:
        stale = _stale(slots)
        stats["stale"] = int(stale.sum())
        if stale.any():
            most = bool(stale.sum() >= (len(times) - 1) / 2)
            step = float(np.median(np.diff([t.timestamp() for t in times])))
            find.append(_f("note" if most else "info", "stale_most" if most else "stale",
                           "stale captures" if most else None, n=int(stale.sum()), total=len(times),
                           hours=_hours([times[i] for i in np.where(stale)[0]], step)))

    # -- regulatory notches: dark / reduced / loaded, against neighbouring loading
    verdict = {"dark": [], "reduced": [], "loaded": [], "weak": []}
    for b in notch_bands:
        inb = (freq >= b["lo"]) & (freq < b["hi"]) & inrange
        if inb.sum() < 2:
            continue
        nb = _mask(freq, [(b["lo"] - profile.guard_mhz - 0.5, b["lo"] - profile.guard_mhz),
                          (b["hi"] + profile.guard_mhz, b["hi"] + profile.guard_mhz + 0.5)]) & ~notch & inrange
        neigh = float(np.median(mean[nb])) if nb.any() else 0.0
        level = float(mean[inb].mean())
        label = b["name"] if b["service"] == "amateur" else f"{b['service']} {b['lo']:g}"
        if neigh < 2.0:
            verdict["weak"].append(label)
        elif level < 0.1:
            verdict["dark"].append(label)
        elif level < 0.4 * neigh:
            verdict["reduced"].append(f"{label} at {level / neigh:.0%}")
        else:
            verdict["loaded"].append(f"{label} at {level / neigh:.0%}")
    stats["notches"] = verdict
    n_ok = len(verdict["dark"]) + len(verdict["reduced"])
    if n_ok or verdict["loaded"]:
        total = n_ok + len(verdict["loaded"])
        if verdict["reduced"]:
            find.append(_f("info", "notches_reduced", profile=profile.key, dark=len(verdict["dark"]),
                           nred=len(verdict["reduced"]), reduced=", ".join(verdict["reduced"]), total=total))
        else:
            find.append(_f("info", "notches", profile=profile.key, dark=len(verdict["dark"]), total=total))
    if verdict["loaded"]:
        find.append(_f("warn", "notch_loaded", "notch loaded", bands=", ".join(verdict["loaded"])))

    # -- persistent gaps the profile doesn't explain
    dead = (M == 0).mean(axis=0) >= 0.5
    cand = dead & ~notch & inrange & alive
    gaps = [(i, j) for i, j in _runs(cand) if j - i + 1 >= GROUP]
    gaps.sort(key=lambda r: r[1] - r[0], reverse=True)
    stats["unexplained_gaps"] = [[round(float(freq[i]), 3), round(float(freq[j]), 3)] for i, j in gaps]
    if gaps:
        parts = []
        for i, j in gaps[:5]:
            lo, hi = float(freq[i]), float(freq[j])
            ov = _overlaps(lo, hi, profile)
            parts.append(_fmt_mhz(lo, hi) + (f" (overlaps {', '.join(ov)})" if ov else ""))
        more = f" and {len(gaps) - 5} more" if len(gaps) > 5 else ""
        find.append(_f("note", "gaps", f"{len(gaps)} unexplained gap{'s' if len(gaps) > 1 else ''}",
                       gaps="; ".join(parts), more=more))

    # -- time-limited switch-offs: normally loaded carriers that go to exactly zero
    if full:
        ev = (M == 0) & (med >= 2) & ~notch
        evc = ev.any(axis=0)
        elig = (med >= 2) & ~notch
        step = np.median(np.diff([t.timestamp() for t in times])) if len(times) > 1 else 300
        # merge carriers with events into regions (allow one group of slack)
        regions = []
        for i, j in _runs(evc):
            if regions and i - regions[-1][1] <= GROUP + 1:
                regions[-1] = (regions[-1][0], j)
            else:
                regions.append((i, j))
        regions = [(i, j) for i, j in regions if j - i + 1 >= GROUP]
        watch = [(b["lo"], b["hi"]) for b in profile.dynamic_watch]
        test = None
        if watch and elig.sum() > 50:
            wm = _mask(freq, watch) & elig
            if wm.sum() >= 10:
                obs = float(evc[wm].mean())
                rng = np.random.default_rng(7)
                ctl = []
                for _ in range(300):
                    off = rng.uniform(0.3, 1.5) * rng.choice([-1, 1])
                    mm = _mask(freq, watch, off=off) & elig
                    if mm.sum() >= 10:
                        ctl.append(float(evc[mm].mean()))
                if ctl:
                    test = {"in_watch": round(obs, 3), "control": round(float(np.mean(ctl)), 3),
                            "p": round(float((np.array(ctl) >= obs).mean()), 3)}
        stats["switch_off_test"] = test
        reg_out = []
        for i, j in regions:
            rows = np.where(ev[:, i:j + 1].any(axis=1))[0]
            if len(rows) < 1:
                continue
            lo, hi = float(freq[i]), float(freq[j])
            ov = _overlaps(lo, hi, profile)
            inw = any(a < hi and lo < b for a, b in watch)
            reg_out.append({"lo": round(lo, 3), "hi": round(hi, 3), "captures": int(len(rows)),
                            "hours": _hours([times[r] for r in rows], step), "overlaps": ov,
                            "in_watch": inw})
        reg_out.sort(key=lambda r: r["captures"], reverse=True)
        stats["switch_offs"] = reg_out
        if test and test["p"] < 0.05 and test["in_watch"] > 2 * test["control"]:
            find.append(_f("info", "switch_cluster", inw=f"{test['in_watch']:.0%}", ctl=f"{test['control']:.0%}"))
        for r in [r for r in reg_out if r["in_watch"]][:4]:
            find.append(_f("info", "switch_off", band=_fmt_mhz(r["lo"], r["hi"]), overlaps=", ".join(r["overlaps"]),
                           n=r["captures"], total=len(times), hours=r["hours"]))
        other = [r for r in reg_out if not r["in_watch"] and r["captures"] >= 2]
        for r in other[:3]:
            ov = f" (overlaps {', '.join(r['overlaps'])})" if r["overlaps"] else ""
            find.append(_f("note", "dead_block", "intermittent dead block", band=_fmt_mhz(r["lo"], r["hi"]),
                           overlaps=ov, n=r["captures"], total=len(times), hours=r["hours"]))

    # -- mains-cycle slots
    if full and slots is not None:
        st = slot_stats(freq, slots, times, notch, tz)
        stats["slots"] = st
        if st:
            find += _slot_findings(st)

    # -- margin: live/dead flipping between consecutive captures
    if full:
        use = inrange & ~notch
        L = M[:, use] > 0
        flip_step = float((L[1:] != L[:-1]).mean())
        flip_any = float((L.any(axis=0) & ~L.all(axis=0)).mean())
        stats.update(flip_step=round(flip_step, 3), flip_any=round(flip_any, 3))
        # repeats of an old map would pass for a stable link
        lvl = "warn" if flip_any >= 0.25 else "note" if flip_any >= 0.10 else "info"
        if lvl != "info" or not most:
            find.append(_f(lvl, "margin_" + lvl, {"warn": "marginal link", "note": "margin", "info": None}[lvl],
                           any=f"{flip_any:.0%}", step=f"{flip_step:.1%}"))

    # -- loading by band, day vs night
    hrs = np.array([t.astimezone(tz).hour for t in times])     # day/night by local time
    day, night = np.isin(hrs, list(DAY_HOURS)), np.isin(hrs, NIGHT_HOURS)
    table = []
    for lo, hi in BANDS:
        m = (freq >= lo) & (freq < hi) & ~notch
        if not m.any():
            continue
        row = {"band": f"{lo:g}–{hi:g}", "all": round(float(M[:, m].mean()), 2)}
        if full and day.sum() >= 3 and night.sum() >= 3:
            row["day"] = round(float(M[day][:, m].mean()), 2)
            row["night"] = round(float(M[night][:, m].mean()), 2)
        table.append(row)
    stats["bands"] = table
    dn = [r for r in table if "day" in r and abs(r["night"] - r["day"]) >= 1.0]
    for r in sorted(dn, key=lambda r: -abs(r["night"] - r["day"]))[:3]:
        d = r["night"] - r["day"]
        find.append(_f("note", "night_less" if d < 0 else "night_more", "day/night difference",
                       band=r["band"], d=f"{abs(d):.1f}", night=r["night"], day=r["day"]))

    # -- path vs noise (needs the reverse direction over the same window)
    if reverse is not None and len(reverse[2]) >= MIN_CAPTURES:
        rf, RM, _rt = reverse
        n = min(len(freq), len(rf))
        fw, rv = M[:, :n].mean(axis=0), RM[:, :n].mean(axis=0)
        f2, notch2 = freq[:n], notch[:n]
        both, asym = [], []
        best = max((float(fw[(f2 >= lo) & (f2 < hi) & ~notch2].mean()) for lo, hi in BANDS
                    if ((f2 >= lo) & (f2 < hi) & ~notch2).any()), default=0)
        for lo, hi in BANDS:
            m = (f2 >= lo) & (f2 < hi) & ~notch2
            if not m.any():
                continue
            a, b = float(fw[m].mean()), float(rv[m].mean())
            if a < 1.0 and b < 1.0 and best >= 3:
                both.append(f"{lo:g}–{hi:g}")
            elif a - b >= 1.5:
                asym.append((f"{lo:g}–{hi:g}", names[0], a, b))     # worse into anchor (reverse receiver)
            elif b - a >= 1.5:
                asym.append((f"{lo:g}–{hi:g}", names[1], a, b))     # worse into peer (this receiver)
        stats["path_vs_noise"] = {"both_weak": both, "asymmetric": [list(x) for x in asym]}
        if both:
            find.append(_f("note", "path_loss", "path loss", bands=", ".join(both)))
        for band, rx, a, b in asym[:3]:
            find.append(_f("note", "noise_near", f"noise near {rx}", band=band, rx=rx,
                           lo=f"{min(a, b):.1f}", hi=f"{max(a, b):.1f}"))
    elif reverse is None:
        stats["path_vs_noise"] = None

    # carriers suppressed relative to their neighbours, for the profile match
    supp = (mean < 0.4 * base) & (base >= 2) & inrange
    return {"findings": find, "stats": stats, "suppressed": (freq, supp, (base >= 2) & inrange)}


def profile_scores(evidence, profiles) -> list[dict]:
    """Score each profile's notch set against the suppressed carriers seen on every
    link: F1 of (expected notch carriers) vs (carriers suppressed vs neighbours)."""
    out = []
    for p in profiles.values():
        tp = fp = fn = 0
        for freq, supp, ok in evidence:
            exp = _mask(freq, [(b["lo"], b["hi"]) for b in p.bands if b.get("kind") == "notch"],
                        p.guard_mhz) & ok
            tp += int((supp & exp).sum())
            fn += int((exp & ~supp).sum())
            fp += int((supp & ~exp).sum())
        f1 = 2 * tp / (2 * tp + fp + fn) if tp else 0.0
        out.append({"key": p.key, "name": p.name, "f1": round(f1, 3), "tp": tp, "fp": fp, "fn": fn})
    out.sort(key=lambda r: -r["f1"])
    return out


# ----- chart --------------------------------------------------------------------
def render_chart(freq, M, times, profile, out: str, title: str, tz=UTC) -> None:
    """The pair's 24-hour waterfall, drawn by the View page's waterfall so the two
    look alike."""
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, os.path.join(os.path.dirname(here), "web"))
    import plot_tonemap as pt
    pt.waterfall([(freq, M[i]) for i in range(len(times))], out, title,
                 [fmt_time(t, tz, "%H:%M") for t in times], profile=profile, figsize=(11, 4.6),
                 subtitle=f"{len(times)} captures, {fmt_time(times[0], tz, '%d %b %H:%M')} → "
                          f"{fmt_time(times[-1], tz, '%d %b %H:%M %Z')}, newest at top")


# ----- whole run -------------------------------------------------------------------
_RANK = {"warn": 2, "note": 1, "info": 0}


def _grade(ln: dict) -> None:
    """A link's overall level, headline finding and tags, from its findings."""
    fs = ln["findings"]
    worst = max(fs, key=lambda f: _RANK[f["level"]])
    flagged = sorted((f for f in fs if _RANK[f["level"]] and f.get("tag")), key=lambda f: -_RANK[f["level"]])
    reduced = ln["stats"].get("reduced", False)
    ln.update(level=worst["level"], headline_idx=fs.index(worst) if _RANK[worst["level"]] else len(fs) - 1,
              reduced=reduced,
              tags=list(dict.fromkeys(f["tag"] for f in flagged)) + (["reduced summary"] if reduced else []))


def run_analysis(captures_dir: str, out_dir: str, profile, profiles, end=None, trigger="manual",
                 hist=None, decoder=None, tz=UTC) -> dict:
    """Analyse the WINDOW_H hours ending at `end`. Times are stored in UTC; `tz`
    (the display zone) sets the result's date, the day/night split and the
    chart's time labels. render_result() turns the stored result into text.
    `hist` is the adapters' labels (labels.py)."""
    end = end or _dt.datetime.now(UTC)
    import labels
    hist = hist or {}
    name = lambda m: labels.label_at(hist, m, end) or m  # noqa: E731
    date = end.astimezone(tz).strftime("%Y-%m-%d")
    chart_dir = os.path.join(out_dir, date)
    if os.path.isdir(chart_dir):
        shutil.rmtree(chart_dir, ignore_errors=True)
    os.makedirs(chart_dir, exist_ok=True)
    result = {"date": date, "generated_utc": _iso(end),
              "window_utc": [_iso(end - _dt.timedelta(hours=WINDOW_H)), _iso(end)],
              "zone": getattr(tz, "key", None) or str(tz),
              "trigger": trigger, "profile": {"key": profile.key, "name": profile.name},
              "links": [], "skipped": [], "notes": []}
    if decoder and decoder.get("state") == "fail":
        result["notes"].append("Skipped: the tone-map decoder check is failing, so carrier numbering "
                               "can't be trusted. See the Status tab.")
        return result
    if decoder and decoder.get("state") in ("pending", "off", "error"):
        result["notes"].append(f"Decoder check is {decoder.get('state')}: numbering not independently "
                               "confirmed for this run.")
    links = collect(captures_dir, end)
    series = {k: load_series(v) for k, v in links.items()}
    evidence = []
    for (a, p), (freq, M, times, S) in sorted(series.items(), key=lambda kv: kv[0]):
        if not len(times):
            result["skipped"].append({"anchor": a, "peer": p, "captures": 0,
                                      "reason": "no readable captures in the window"})
            continue
        rev = series.get((p, a))
        r = analyse_link(freq, M, times, profile, reverse=rev[:3] if rev and len(rev[2]) else None,
                         names=(_token(a), _token(p)), tz=tz, slots=S)
        if r["suppressed"] is not None:
            evidence.append(r["suppressed"])
        slug = f"{a.replace(':', '')}_{p.replace(':', '')}"
        try:
            render_chart(freq, M, times, profile, os.path.join(chart_dir, slug + ".png"),
                         f"Last {WINDOW_H} hours", tz=tz)
            chart = slug + ".png"
        except Exception:
            chart = None
        result["links"].append({"anchor": a, "peer": p, "anchor_name": name(a), "peer_name": name(p),
                                "findings": r["findings"], "stats": r["stats"], "chart": chart})
    compare_slots(result["links"])
    for ln in result["links"]:
        _grade(ln)
    if evidence:
        scores = profile_scores(evidence, profiles)
        best = scores[0]
        active = next(s for s in scores if s["key"] == profile.key)
        if best["key"] == profile.key or best["f1"] - active["f1"] < 0.02:
            verdict = (f"The notches seen match the active profile ({profile.key}) best "
                       f"(score {active['f1']:.2f}).")
        else:
            verdict = (f"The notches seen match {best['key']} ({best['name']}) better than the active "
                       f"profile {profile.key} ({best['f1']:.2f} vs {active['f1']:.2f}). Consider switching "
                       "in Configure.")
        result["profile_match"] = {"best": best["key"], "scores": scores, "verdict": verdict}
    return result


def _data_lock():
    """The collector's data lock (so retention never runs against a half-applied import);
    a no-op when run offline."""
    import contextlib
    return _backend.data_lock() if _backend is not None else contextlib.nullcontext()


def _save(out_dir: str, result: dict, keep: int = DEFAULT_KEEP) -> str:
    with _data_lock():
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, result["date"] + ".json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=1)
        os.replace(tmp, path)
        if _backend is None:          # offline; in the service the retention pass does this
            retire_results(out_dir, keep)
    return path


CHART_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}\.png")


def _dates(out_dir: str) -> list[str]:
    return sorted(os.path.basename(f)[:10] for f in glob.glob(os.path.join(out_dir, "????-??-??.json")))


def _valid_date(date: str) -> bool:
    try:
        _dt.date.fromisoformat(date)
        return len(date) == 10
    except (TypeError, ValueError):
        return False


def delete_result(out_dir: str, date: str) -> bool:
    if not _valid_date(date):
        return False
    with _data_lock():
        return _delete_result(out_dir, date)


def _delete_result(out_dir: str, date: str) -> bool:
    found = False
    p = os.path.join(out_dir, date + ".json")
    if os.path.exists(p):
        os.remove(p)
        found = True
    d = os.path.join(out_dir, date)
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)
        found = True
    return found


def retire_results(out_dir: str, keep: int, via: str = "") -> int:
    """Keep the newest `keep` daily results (0 = keep all); returns how many removed.
    Logs the dates removed (prefixed with `via`, e.g. the UI and its client)."""
    if keep <= 0:
        return 0
    gone = []
    with _data_lock():
        for date in _dates(out_dir)[:-keep]:
            if delete_result(out_dir, date):
                gone.append(date)
    if gone:
        _log(f"{via + ': ' if via else ''}retired daily analyses {', '.join(gone)} (keeping the newest {keep})")
    return len(gone)


def _log(msg: str) -> None:
    if _backend is not None and hasattr(_backend, "log"):
        _backend.log(msg)
    else:
        sys.stderr.write(msg + "\n")


def history(out_dir: str, tz=UTC) -> list[dict]:
    out = []
    for date in _dates(out_dir):
        p = os.path.join(out_dir, date + ".json")
        try:
            size = os.path.getsize(p)
            for f in glob.glob(os.path.join(out_dir, date, "*")):
                size += os.path.getsize(f)
        except OSError:              # removed meanwhile (retention or a delete)
            continue
        try:
            with open(p, encoding="utf-8") as fh:
                r = json.load(fh)
        except Exception:
            r = {}
        gen = fmt_time(r["generated_utc"], tz) if r.get("generated_utc") else r.get("generated_at", "")
        out.append({"date": date, "trigger": r.get("trigger", "?"), "generated_at": gen,
                    "profile": (r.get("profile") or {}).get("key", ""),
                    "links": len(r.get("links", [])),
                    "reduced": sum(1 for l in r.get("links", []) if l.get("reduced")),
                    "warn": sum(1 for l in r.get("links", []) if l.get("level") == "warn"),
                    "bytes": size})
    return out


def load_result(out_dir: str, date: str | None = None) -> dict | None:
    dates = _dates(out_dir)
    if not dates:
        return None
    date = date if date in dates else dates[-1]
    try:
        with open(os.path.join(out_dir, date + ".json"), encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def zip_result(out_dir: str, date: str) -> bytes | None:
    import io
    import zipfile
    if not _valid_date(date) or not os.path.exists(os.path.join(out_dir, date + ".json")):
        return None
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(os.path.join(out_dir, date + ".json"), f"{date}/{date}.json")
        for f in sorted(glob.glob(os.path.join(out_dir, date, "*.png"))):
            z.write(f, f"{date}/{os.path.basename(f)}")
    return buf.getvalue()


# ----- service integration (collector process) ---------------------------------------
def out_dir() -> str:
    return os.path.join(_backend.DATA_DIR, "analysis")


def run(trigger: str = "manual") -> dict | None:
    """Run now (blocking). Returns the result, or None if a run is already going."""
    if not _run_lock.acquire(blocking=False):
        return None
    _state.update(running=True, started=time.time(), error=None, trigger=trigger)
    try:
        import regprofile
        _d, profiles = regprofile.load_all()
        res = run_analysis(_backend.CAPTURE_DIR, out_dir(), _backend.REG_PROFILE, profiles,
                           trigger=trigger, hist=_backend.load_labels(),
                           decoder=_backend._xcheck_status(), tz=_tz())
        _save(out_dir(), res, getattr(_backend, "ANALYSIS_KEEP", DEFAULT_KEEP))
        _state["pairs"] = len(res["links"])
        if trigger == "scheduled":
            with open(os.path.join(out_dir(), ".last_scheduled"), "w") as fh:
                fh.write(res["date"])
        sys.stderr.write(f"daily analysis ({trigger}): {len(res['links'])} link(s) analysed, "
                         f"{len(res['skipped'])} skipped\n")
        sys.stderr.flush()
        if hasattr(_backend, "retention_pass"):   # now that the analysis has read its window
            _backend.retention_pass("after the daily analysis")
        return res
    except Exception as e:
        _state["error"] = f"{e.__class__.__name__}: {e}"
        sys.stderr.write(f"daily analysis failed: {_state['error']}\n")
        return None
    finally:
        _state.update(running=False, finished=time.time())
        _run_lock.release()
        if hasattr(_backend, "release_memory"):
            _backend.release_memory()     # the run's arrays are freed; give the memory back


def run_async(trigger: str = "manual") -> bool:
    if _state["running"]:
        return False
    threading.Thread(target=run, args=(trigger,), daemon=True).start()
    return True


def latest(date: str | None = None) -> dict:
    """The result for `date` (default: the newest), the dates available, and run status."""
    st = dict(_state)
    st["next_scheduled"] = _next_scheduled()
    return {"result": render_result(load_result(out_dir(), date), _tz(), _backend.load_labels()), "dates": _dates(out_dir())[::-1],
            "status": st}


def chart_path(date: str, name: str) -> str | None:
    if not _valid_date(date) or not CHART_NAME_RE.fullmatch(name or ""):
        return None
    p = os.path.join(out_dir(), date, name)
    return p if os.path.isfile(p) else None


def _tz():
    return getattr(_backend, "TZ", None) or UTC


def _due(now_local: _dt.datetime, t: str) -> _dt.datetime:
    h, m = (int(x) for x in t.split(":"))
    return now_local.replace(hour=h, minute=m, second=0, microsecond=0)


def _next_scheduled() -> str | None:
    """The next scheduled run, shown in the display zone (the time is a wall-clock
    time in that zone, so it follows daylight-saving changes)."""
    t = _backend.ANALYSIS_TIME if _backend else ""
    if not t:
        return None
    tz = _tz()
    now = _dt.datetime.now(tz)
    nxt = _due(now, t)
    if nxt <= now or _last_scheduled() == now.strftime("%Y-%m-%d"):
        nxt = _due(now + _dt.timedelta(days=1), t)
    return nxt.strftime("%Y-%m-%d %H:%M %Z")


def _last_scheduled() -> str:
    try:
        with open(os.path.join(out_dir(), ".last_scheduled")) as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _scheduler() -> None:
    # Fires when the clock passes the set time while running. No catch-up of a run
    # missed while stopped (or of a time set to one already past today): that would
    # contradict the "next scheduled run" the UI shows. Run now covers those cases.
    # The set time is a wall-clock time in the configured display zone.
    prev = _dt.datetime.now(UTC)
    while True:
        time.sleep(20)
        try:
            now = _dt.datetime.now(UTC)
            t = _backend.ANALYSIS_TIME
            if t:
                local = now.astimezone(_tz())
                due = _due(local, t)
                if prev < due <= now and _last_scheduled() != local.strftime("%Y-%m-%d") \
                        and not _state["running"]:
                    run("scheduled")
            prev = now
        except Exception:
            pass


def start(backend) -> None:
    global _backend
    _backend = backend
    threading.Thread(target=_scheduler, daemon=True).start()


# ----- offline -----------------------------------------------------------------------
def main(argv=None) -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, os.path.join(os.path.dirname(here), "collector"))
    import regprofile
    ap = argparse.ArgumentParser(description="pln-monitor daily analysis (offline)")
    ap.add_argument("captures")
    ap.add_argument("--profile")
    ap.add_argument("--out", default="analysis-out")
    ap.add_argument("--end", help="window end, ISO UTC (default: newest capture)")
    ap.add_argument("--tz", default="UTC", help="display / day-night time zone, e.g. Europe/London")
    a = ap.parse_args(argv)
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(a.tz)
    default, profiles = regprofile.load_all()
    prof = profiles[a.profile or default]
    if a.end:
        end = _dt.datetime.fromisoformat(a.end.replace("Z", "+00:00"))
    else:
        ts = [p[2] for p in (_parse_name(f) for f in glob.glob(os.path.join(a.captures, "*.csv"))) if p]
        end = max(ts) if ts else _dt.datetime.now(UTC)
    res = run_analysis(a.captures, a.out, prof, profiles, end=end, tz=tz)
    print(json.dumps(render_result(res, tz), indent=1, ensure_ascii=False))
    _save(a.out, res, 0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
