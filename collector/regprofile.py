"""Regulatory profiles: which bands a powerline adapter is expected to notch.

Loads regulatory/profiles.json (standard library only, shared by the collector
and the web side). The profile only changes how tone maps are *interpreted*
(what counts as a regulatory notch vs a channel gap); it cannot change what the
adapters do.
"""
from __future__ import annotations

import json
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROFILES_FILE = os.environ.get("PLC_REG_PROFILES_FILE",
                               os.path.join(_ROOT, "regulatory", "profiles.json"))


class Profile:
    def __init__(self, key: str, d: dict):
        self.key = key
        self.name = d["name"]
        self.psd_step_mhz = float(d.get("psd_step_mhz", 30.0))
        self.guard_mhz = float(d.get("guard_mhz", 0.0))
        self.bands = d.get("bands", [])
        self.dynamic_watch = d.get("dynamic_watch", [])
        self.notes = d.get("notes", [])
        self._notches = [(b["lo"] - self.guard_mhz, b["hi"] + self.guard_mhz)
                         for b in self.bands if b.get("kind") == "notch"]

    def in_notch(self, fq: float) -> bool:
        """True if fq lies in a band this profile expects to be dark (incl. guard)."""
        return any(lo <= fq < hi for lo, hi in self._notches)

    def as_dict(self) -> dict:
        return {"key": self.key, "name": self.name, "psd_step_mhz": self.psd_step_mhz,
                "guard_mhz": self.guard_mhz, "bands": self.bands,
                "dynamic_watch": self.dynamic_watch, "notes": self.notes}


def load_all(path: str = PROFILES_FILE) -> tuple[str, dict[str, Profile]]:
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    profs = {k: Profile(k, v) for k, v in raw["profiles"].items()}
    return raw.get("default", next(iter(profs))), profs


def load(key: str | None = None, path: str = PROFILES_FILE) -> Profile:
    default, profs = load_all(path)
    key = key or default
    if key not in profs:
        raise SystemExit(f"unknown regulatory profile {key!r}; available: {', '.join(profs)}")
    return profs[key]
