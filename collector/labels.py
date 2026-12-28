"""Adapter labels: what the operator calls each adapter, and since when.

A label only says which adapter is meant; it carries no location or state. Everything
recorded shows the label its adapter had at the time.

The labels are {MAC: [entry, ...]}, oldest entry first:

    {"from": None | "2026-01-31T14:00:00Z", "label": "Study" | ""}

The first entry has no start ("from" is None: as far back as anything goes); each entry
lasts until the next one starts. "" means no label.

This module only holds the rules. Storage, locking and the display zone are the
collector's (load_labels, change_labels).
"""
from __future__ import annotations

import copy
import datetime as _dt

UTC = _dt.timezone.utc
FMT = "%Y-%m-%dT%H:%M:%SZ"
MAX_ENTRIES = 200                 # per adapter
_MIN = _dt.datetime.min.replace(tzinfo=UTC)
_MAX = _dt.datetime.max.replace(tzinfo=UTC)


def parse_time(s: str) -> _dt.datetime:
    return _dt.datetime.strptime(s, FMT).replace(tzinfo=UTC)


def iso(t: _dt.datetime) -> str:
    return t.astimezone(UTC).strftime(FMT)


def _start(e: dict) -> _dt.datetime:
    return parse_time(e["from"]) if e["from"] else _MIN


def label_at(labels: dict, mac: str, t: _dt.datetime | None = None) -> str:
    """The adapter's label at `t` (default: the latest), or ""."""
    out = ""
    for e in labels.get(mac) or []:
        if t is None or _start(e) <= t:
            out = e["label"]
    return out


def current(labels: dict) -> dict[str, str]:
    return {m: n for m in labels if (n := label_at(labels, m))}


def changes(labels: dict, mac: str, start: _dt.datetime, end: _dt.datetime) -> list[tuple]:
    """[(time, label before, label after)] for the changes after `start`, up to `end`."""
    es = labels.get(mac) or []
    return [(_start(b), a["label"], b["label"]) for a, b in zip(es, es[1:]) if start < _start(b) <= end]


def used_by_another(labels: dict, mac: str, label: str) -> bool:
    """Whether another adapter has, or once had, this label."""
    return any(e["label"].casefold() == label.casefold() for m, es in labels.items() if m != mac for e in es)


def clashes(labels: dict) -> dict[tuple, tuple]:
    """Two adapters with one label at the same time: {(MAC, MAC, label): (from, until, label)}."""
    spans: dict[str, list[tuple]] = {}
    for mac, es in labels.items():
        for i, e in enumerate(es):
            if e["label"]:
                spans.setdefault(e["label"].casefold(), []).append(
                    (_start(e), _start(es[i + 1]) if i + 1 < len(es) else _MAX, mac, e["label"]))
    out = {}
    for ss in spans.values():
        ss.sort(key=lambda s: s[:3])
        for i, a in enumerate(ss):
            for b in ss[i + 1:]:
                lo, hi = max(a[0], b[0]), min(a[1], b[1])
                if a[2] != b[2] and lo < hi:
                    out[tuple(sorted((a[2], b[2]))) + (a[3].casefold(),)] = (lo, hi, a[3])
    return out


def _merge(entries: list[dict]) -> list[dict]:
    """Drop entries that change nothing (the same label as the one before)."""
    out: list[dict] = []
    for e in entries:
        if not out or out[-1]["label"] != e["label"]:
            out.append(e)
    return out


def check(entries, clean) -> list[dict]:
    """One adapter's labels from outside (a file or a bundle), checked; raises ValueError."""
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_ENTRIES:
        raise ValueError("expected a list of labels")
    out, prev = [], None
    for i, e in enumerate(entries):
        if not isinstance(e, dict) or set(e) != {"from", "label"}:
            raise ValueError("bad entry")
        if not isinstance(e["label"], str) or clean(e["label"]) != e["label"]:
            raise ValueError("bad label")
        if (e["from"] is None) != (i == 0):
            raise ValueError("only the first entry has no start")
        if e["from"] is not None:
            if not isinstance(e["from"], str):
                raise ValueError("bad time")
            t = parse_time(e["from"])
            if prev is not None and t <= prev:
                raise ValueError("entries out of order")
            prev = t
        out.append({"from": e["from"], "label": e["label"]})
    return _merge(out)


def apply(labels: dict, actions: list[dict], now: _dt.datetime, show=iso) -> dict:
    """The labels after `actions`, all or nothing. Raises ValueError with a message for the
    person who asked. `show` formats a time for those messages.

      set     mac, label, at           from `at` onwards; without `at`, for everything
                                       recorded so far as well
      edit    mac, entry, label, at    correct one entry (`entry` is its "from")
      remove  mac, entry               the label before it carries on instead
    """
    new = copy.deepcopy(labels)

    def when(a) -> str:
        t = a.get("at")
        if not isinstance(t, _dt.datetime):
            raise ValueError("say from when")
        if t > now:
            raise ValueError("that time is in the future")
        return iso(t)

    for a in actions:
        es = new.setdefault(a["mac"], [{"from": None, "label": ""}])
        if a["do"] == "set" and a.get("at") is None:
            es[:] = [{"from": None, "label": a["label"]}]
        elif a["do"] == "set":
            t = when(a)
            if es[-1]["from"] and t < es[-1]["from"]:
                raise ValueError(f"\"{es[-1]['label'] or 'no label'}\" only started at "
                                 f"{show(parse_time(es[-1]['from']))}. Give a later time, or correct that one "
                                 "under Past labels first")
            if t == es[-1]["from"]:
                es[-1]["label"] = a["label"]              # changed again within the same minute
            else:
                es.append({"from": t, "label": a["label"]})
        elif a["do"] in ("edit", "remove"):
            i = next((k for k, e in enumerate(es) if e["from"] == a["entry"]), None)
            if i is None:
                raise ValueError("that entry has changed meanwhile: reload the page")
            if a["do"] == "remove":
                if i == 0:
                    raise ValueError("the first label can't be removed, only changed")
                del es[i]
                continue
            es[i]["label"] = a["label"]
            if i:
                es[i]["from"] = when(a)
                if (es[i - 1]["from"] or "") >= es[i]["from"]:
                    raise ValueError(f"it has to start after the label before it ({show(_start(es[i - 1]))})")
                if i + 1 < len(es) and es[i + 1]["from"] <= es[i]["from"]:
                    raise ValueError(f"it has to start before the next label ({show(_start(es[i + 1]))})")
        else:
            raise ValueError("unknown action")
    new = {m: _merge(es) for m, es in new.items()}
    new = {m: es for m, es in new.items() if len(es) > 1 or es[0]["label"]}
    if any(len(es) > MAX_ENTRIES for es in new.values()):
        raise ValueError(f"an adapter can have at most {MAX_ENTRIES} labels")
    before = clashes(labels)                 # any that are already there don't block other changes
    for key, (lo, hi, label) in clashes(new).items():
        if key in before:
            continue
        since = "" if lo == _MIN else f" from {show(lo)}"
        until = "" if hi == _MAX else f" until {show(hi)}"
        raise ValueError(f"two adapters can't both be \"{label}\" at once: {key[0]} and {key[1]} would be{since}{until}")
    return new
