#!/usr/bin/env python3
"""Plot QCA7500 tone-map captures as bit-loading views.

Input is the per-carrier CSV the collector writes (carrier, freq_mhz, s0..s5,
bits_mean). Two views:

  spectrum   the newest capture's bit-loading, over the typical (10th-90th
             percentile) and full (min-max) range of the captures in the span;
             annotated with the regulatory profile's notches (verdict judged
             against neighbouring loading), channel gaps, the PSD step and the
             band edge. Optional: annotations off; a second capture to compare.
  waterfall  captures over time as a frequency x time heatmap.

Y / colour is bits per carrier (the device's actual bit-loading); there is no
measured SNR. Every view takes an optional `profile` (regprofile.Profile); the
default is the profiles file's default. freq(MHz) = (carrier + 74) / 40.96.
"""
from __future__ import annotations

import argparse
import csv
import os
import sys

from matplotlib.figure import Figure
from matplotlib.backends.backend_agg import FigureCanvasAgg

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "collector"))
import regprofile  # noqa: E402


def _new_fig(figsize, dpi=140):
    """Create a standalone Agg figure+axes via the OO API (no pyplot global state,
    so a long-running server doesn't accumulate figures). The figure is released
    by normal GC once the caller drops it -- no plt.close() needed."""
    fig = Figure(figsize=figsize, dpi=dpi)
    FigureCanvasAgg(fig)          # attach an Agg canvas so fig.savefig() works
    return fig, fig.subplots()


CARRIERS_PER_MHZ = 40.96  # open-plc-utils pib.h INDEX_TO_FREQ: freq = (carrier + 74) / 40.96
_SHORT = {"amateur": None, "aeronautical mobile (R)": "AM", "CB": "CB"}

# colours
LINE = "#1d4f91"                           # newest capture
RANGE = "#2a7de1"                          # typical / full range bands
COMPARE = "#d1495b"                        # compared capture
GAP = "#d1495b"                            # channel gap
TX_FILL, TX_EDGE = "#e0922f", "#9a4f08"    # orange hatch: notched band loaded near its neighbours
DARK_FILL = "#6b7280"                      # grey: notched band (dark or reduced)
PSD_FILL = "#e0922f"                       # power-capped zone above the PSD step

LOADED_RATIO = 0.4    # a notched band counts as "loaded" at >= 40% of its neighbours' loading
NEIGHBOUR_MIN = 2.0   # ...and only where the neighbours carry at least 2 bits (else: can't tell)
MAX_RANGE_CAPTURES = 120


def _prof(profile):
    return profile if profile is not None else regprofile.load()


def _notched(p):
    """The profile's notch bands as (label, lo, hi, service)."""
    out = []
    for b in p.bands:
        if b.get("kind") != "notch":
            continue
        short = _SHORT.get(b["service"], b["service"][:3])
        out.append((b["name"] if short is None else short, b["lo"], b["hi"], b["service"]))
    return out


def _label_bands(ax, bands, top=11.8):
    """Small rotated labels over each regulatory band, staggered where crowded."""
    prev, low = None, False
    for label, lo, hi, _svc in sorted(bands, key=lambda b: b[1]):
        mid = (lo + hi) / 2
        low = (not low) if prev is not None and mid - prev < 0.45 else False
        ax.text(mid, top - (1.6 if low else 0), label, rotation=90, fontsize=6, ha="center", va="top",
                color="#444", zorder=5)
        prev = mid


def notch_verdicts(freq, level, p):
    """For each notched band: 'loaded' if its mean loading is >= LOADED_RATIO of the
    neighbouring carriers' (within 0.5 MHz outside the guard, excluding other
    notches), 'quiet' if below, 'unknown' where the neighbours are too weak to
    judge. `level` is per-carrier loading (e.g. the mean over the span). An
    EN 50561-1 notch is a power reduction, not silence, so a sliver of loading
    inside a working notch on a strong link is expected -- hence the ratio test."""
    import numpy as np
    f = np.asarray(freq)
    lv = np.asarray(level)
    g = p.guard_mhz
    notch_mask = np.zeros(len(f), bool)
    for _l, lo, hi, _s in _notched(p):
        notch_mask |= (f >= lo - g) & (f < hi + g)
    out = []
    for label, lo, hi, svc in _notched(p):
        inb = (f >= lo) & (f < hi)
        nb = (((f >= lo - g - 0.5) & (f < lo - g)) | ((f >= hi + g) & (f < hi + g + 0.5))) & ~notch_mask
        if inb.sum() == 0:
            continue
        neigh = float(np.median(lv[nb])) if nb.any() else 0.0
        inside = float(lv[inb].mean())
        if neigh < NEIGHBOUR_MIN:
            v = "loaded" if inside >= NEIGHBOUR_MIN * LOADED_RATIO else "unknown"
        else:
            v = "loaded" if inside >= LOADED_RATIO * neigh else "quiet"
        out.append({"label": label, "lo": lo, "hi": hi, "service": svc, "verdict": v,
                    "ratio": (inside / neigh) if neigh else None})
    return out


def load(csv_path: str):
    freq, bits = [], []
    with open(csv_path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            freq.append(float(row["freq_mhz"]))
            bits.append(float(row["bits_mean"]))
    return freq, bits


def _titles(ax, title, sub):
    ax.text(0.0, 1.12, title, transform=ax.transAxes, fontsize=13, fontweight="bold", va="bottom")
    ax.text(0.0, 1.03, sub, transform=ax.transAxes, fontsize=9.5, color="#555", va="bottom")


def spectrum(captures, out, title, labels, profile=None, annotate=True, compare=None):
    """Newest capture over the range of the captures in the span.

    captures: [(freq, bits), ...] oldest first; the last is the newest.
    labels:   per-capture labels (the newest's is shown in the subtitle).
    compare:  optional (freq, bits, label) drawn as a contrasting line.
    """
    import numpy as np
    import matplotlib.patches as mpatches
    from matplotlib.lines import Line2D

    p = _prof(profile)
    psd = p.psd_step_mhz
    m = min(len(b) for _, b in captures)
    f = np.asarray(captures[-1][0][:m], dtype=float)
    G = np.array([b[:m] for _, b in captures], dtype=float)
    latest = G[-1]
    n = len(G)
    active = latest > 0
    band_edge = float(f[active].max()) if active.any() else 0.0
    start_f = float(f[active].min()) if active.any() else 0.0

    fig = Figure(figsize=(11, 5.6), dpi=140, layout="constrained")
    FigureCanvasAgg(fig)
    gs = fig.add_gridspec(2, 1, height_ratios=[8, 1.15])
    ax, lax = fig.add_subplot(gs[0]), fig.add_subplot(gs[1])
    lax.axis("off")
    handles = []
    sub = []
    if labels and labels[-1]:
        sub.append(labels[-1])
    sub.append(f"{int(active.sum())} active carriers")

    if annotate:
        verdicts = notch_verdicts(f, G.mean(axis=0), p)
        g = p.guard_mhz
        loaded = [v for v in verdicts if v["verdict"] == "loaded"]
        for v in verdicts:
            if g:
                ax.axvspan(v["lo"] - g, v["lo"], color=DARK_FILL, alpha=0.08, lw=0, zorder=0)
                ax.axvspan(v["hi"], v["hi"] + g, color=DARK_FILL, alpha=0.08, lw=0, zorder=0)
            if v["verdict"] == "loaded":
                ax.axvspan(v["lo"], v["hi"], facecolor=TX_FILL, alpha=0.22, hatch="////",
                           edgecolor=TX_EDGE, linewidth=0.0, zorder=0)
            else:
                ax.axvspan(v["lo"], v["hi"], color=DARK_FILL, alpha=0.18, lw=0, zorder=0)
        _label_bands(ax, _notched(p))
        if band_edge > psd:
            ax.axvspan(psd, band_edge, color=PSD_FILL, alpha=0.10, lw=0, zorder=0)
        # channel gaps: dead in the newest capture, inside the operating band, below
        # the PSD step and outside every notch (+guard)
        half = 0.5 / CARRIERS_PER_MHZ
        is_gap = (f >= start_f) & (f < psd) & (latest <= 0) & np.array([not p.in_notch(x) for x in f])
        runs, i = [], 0
        while i < len(f):
            if is_gap[i]:
                j = i
                while j + 1 < len(f) and is_gap[j + 1]:
                    j += 1
                runs.append((f[i], f[j]))
                i = j + 1
            else:
                i += 1
        for lo, hi in runs:
            ax.axvspan(lo - half, hi + half, color=GAP, alpha=0.32, lw=0, zorder=1)
        box = dict(boxstyle="round,pad=0.2", facecolor="white", edgecolor="none", alpha=0.8)
        ax.axvline(psd, color="#444", ls="--", lw=1, zorder=6)
        ax.text(psd + 0.3, 11.6, f"{psd:g} MHz PSD step", fontsize=8, color="#333", va="top",
                bbox=box, zorder=7)
        if band_edge:
            ax.axvline(band_edge, color="#444", ls=":", lw=1, zorder=6)
            ax.text(band_edge - 0.3, 11.6, f"band edge {band_edge:.1f} MHz", fontsize=8, color="#333",
                    va="top", ha="right", bbox=box, zorder=7)
        sub.append(f"{int(is_gap.sum())} gap carriers <{psd:g} MHz ({len(runs)} runs)")
        sub.append(f"notched bands: {len(loaded)} loaded of {len(verdicts)}"
                   + (f" ({', '.join(v['label'] for v in loaded)})" if loaded else ""))
        sub.append(f"profile {p.key}")

    if n > 1:                                      # range over the span, behind the line
        ax.fill_between(f, G.min(axis=0), G.max(axis=0), step="mid", color=RANGE, alpha=0.12, lw=0, zorder=2)
        ax.fill_between(f, np.percentile(G, 10, axis=0), np.percentile(G, 90, axis=0), step="mid",
                        color=RANGE, alpha=0.30, lw=0, zorder=3)
        handles += [mpatches.Patch(color=RANGE, alpha=0.30, label=f"typical range over span (10–90%, {n} captures)"),
                    mpatches.Patch(color=RANGE, alpha=0.12, label="full range over span (min–max)")]
    if n > 1 or compare:
        ax.plot(f, latest, drawstyle="steps-mid", color=LINE, lw=0.9, zorder=4)
        handles.insert(0, Line2D([], [], color=LINE, lw=1.4, label="newest capture"))
    else:                                          # a single capture: filled, as before
        ax.fill_between(f, latest, step="mid", color=RANGE, alpha=0.85, lw=0, zorder=3)
        handles.insert(0, mpatches.Patch(color=RANGE, alpha=0.85, label="bit-loading (newest capture)"))
    if compare:
        cf, cb, clab = compare
        k = min(len(cf), len(cb))
        ax.plot(cf[:k], cb[:k], drawstyle="steps-mid", color=COMPARE, lw=0.9, zorder=5)
        handles.append(Line2D([], [], color=COMPARE, lw=1.4, label=f"compared: {clab}"))
    if annotate:
        handles += [
            mpatches.Patch(color=GAP, alpha=0.32, label="channel gap (dead in newest, not regulatory)"),
            mpatches.Patch(color=DARK_FILL, alpha=0.18, label="notched band, quiet (AM = aeronautical)"),
            mpatches.Patch(facecolor=TX_FILL, alpha=0.30, hatch="////", edgecolor=TX_EDGE,
                           label=f"notched band loaded (≥{LOADED_RATIO:.0%} of neighbours)"),
            mpatches.Patch(color=PSD_FILL, alpha=0.10, label=f"power-capped above {psd:g} MHz"),
        ]
    ax.set_xlim(0, float(f.max()) if len(f) else 1)
    ax.set_ylim(0, 12)
    ax.set_xlabel("Frequency (MHz)  —  (carrier + 74) / 40.96")
    ax.set_ylabel("Bits per carrier")
    ax.grid(alpha=0.25)
    import textwrap
    fig.suptitle(title, x=0.01, ha="left", fontsize=13, fontweight="bold")
    ax.set_title("\n".join(textwrap.wrap("  ·  ".join(sub), 150)), loc="left", fontsize=9.5, color="#555")
    # the legend gets its own row under the plot, so it never covers the data
    lax.legend(handles=handles, loc="center", ncol=3, fontsize=7.5, frameon=False)
    fig.savefig(out)


def waterfall(captures, out, title, labels, profile=None, figsize=(11, 5.6), subtitle=None):
    """Frequency x time heatmap, newest capture at the top. Fixed figure size
    whatever the number of captures; a strip above marks the profile's notches
    (grey) and the broadcast bands it watches for switch-offs (teal); the colour
    scale sits horizontally underneath. Also renders the daily-summary chart."""
    import numpy as np
    p = _prof(profile)
    m = min(len(bits) for _, bits in captures)   # captures can differ in length (e.g. corrected pre-fix ones)
    freq0 = np.asarray(captures[0][0][:m], dtype=float)
    half = 0.5 / CARRIERS_PER_MHZ
    x0, x1 = float(freq0[0]) - half, float(freq0[-1]) + half   # each column centred on its carrier
    grid = np.array([bits[:m] for _, bits in captures], dtype=float)  # rows = time (oldest first)
    n = len(captures)
    fig = Figure(figsize=figsize, dpi=140, layout="constrained")
    FigureCanvasAgg(fig)
    gs = fig.add_gridspec(3, 1, height_ratios=[0.3, 9, 0.28])
    strip, ax, cax = fig.add_subplot(gs[0]), fig.add_subplot(gs[1], sharex=None), fig.add_subplot(gs[2])
    for b in p.bands:                              # regulatory strip, on the same frequency axis
        if b.get("kind") == "notch":
            strip.axvspan(b["lo"] - p.guard_mhz, b["hi"] + p.guard_mhz, ymin=0.45, color=DARK_FILL, lw=0)
        elif b.get("kind") == "reduced":
            strip.axvspan(b["lo"], b["hi"], ymin=0.45, color=DARK_FILL, alpha=0.35, lw=0)
    for b in p.dynamic_watch:
        strip.axvspan(b["lo"], b["hi"], ymax=0.4, color="#17a398", lw=0)
    for a_ in (strip, ax):
        a_.set_xlim(x0, x1)
    strip.set_yticks([])
    strip.set_xticks([])
    for sp in strip.spines.values():
        sp.set_visible(False)
    sub = subtitle or f"{n} captures, newest at top"
    strip.set_title(f"{sub}  ·  strip: grey = regulatory notches (profile {p.key}), teal = broadcast bands",
                    loc="left", fontsize=9.5, color="#555")
    im = ax.imshow(grid, aspect="auto", origin="lower", cmap="viridis",
                   vmin=0, vmax=12, extent=[x0, x1, 0, n], interpolation="nearest")
    ax.set_xlabel("Frequency (MHz)  —  (carrier + 74) / 40.96")
    if labels:
        step = max(1, -(-n // 10))                 # at most ~10 time labels
        idx = sorted(set(range(n - 1, -1, -step)))  # always label the newest row
        ax.set_yticks([i + 0.5 for i in idx])
        ax.set_yticklabels([labels[i] for i in idx], fontsize=8)
    else:
        ax.set_yticks([])
    cb = fig.colorbar(im, cax=cax, orientation="horizontal")
    cb.set_label("Bits per carrier", fontsize=9)
    cb.ax.tick_params(labelsize=8)
    fig.suptitle(title, x=0.01, ha="left", fontsize=13, fontweight="bold")
    fig.savefig(out)


MODES = {"spectrum": spectrum, "waterfall": waterfall}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Plot tone-map CSV(s) as bit-loading views.")
    ap.add_argument("csv", nargs="+", help="per-carrier CSV file(s), oldest first (the last is the newest)")
    ap.add_argument("-o", "--out", default="tonemap.png")
    ap.add_argument("--mode", choices=list(MODES), default="spectrum")
    ap.add_argument("--title", default="PLP1200 / QCA7500 bit-loading")
    ap.add_argument("--labels", help="comma-separated per-capture labels")
    ap.add_argument("--profile", help="regulatory profile key (default: the profiles file's default)")
    ap.add_argument("--plain", action="store_true", help="spectrum without annotations")
    ap.add_argument("--compare", metavar="CSV", help="spectrum: a capture to draw for comparison")
    args = ap.parse_args(argv)

    captures = [load(p) for p in args.csv]
    labels = [s.strip() for s in args.labels.split(",")] if args.labels else \
        [os.path.splitext(os.path.basename(p))[0] for p in args.csv]
    prof = regprofile.load(args.profile)
    if args.mode == "spectrum":
        cmp_ = (*load(args.compare), os.path.basename(args.compare)) if args.compare else None
        spectrum(captures, args.out, args.title, labels, profile=prof, annotate=not args.plain, compare=cmp_)
    else:
        waterfall(captures, args.out, args.title, labels, profile=prof)
    print(f"wrote {args.out} ({args.mode}, {len(captures)} capture(s))")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
