"""AMD GPU clock / DPM status from sysfs (no external tools required).

Reads ``/sys/class/drm/card*/device/pp_dpm_sclk`` and
``power_dpm_force_performance_level``. Setting a DPM level writes sysfs and
therefore requires root; nothing in this project changes clocks automatically.
"""

from __future__ import annotations

import glob
import os
import re
import sys
from pathlib import Path

_SYSFS_GLOB = "/sys/class/drm/card*/device/pp_dpm_sclk"
_STATE_RE = re.compile(r"^\s*(?P<state>[A-Za-z0-9]+):\s+(?P<mhz>\d+)\s*Mhz\s*(?P<active>\*)?\s*$")


def _card_sort_key(path: str) -> tuple[int, str]:
    match = re.search(r"card(\d+)", path)
    return (int(match.group(1)) if match else 10**9, path)


def read_card(sclk_path: str) -> dict[str, object]:
    dev = Path(sclk_path).parent
    card = dev.parent.name  # .../cardN/device -> cardN
    dpm_path = dev / "power_dpm_force_performance_level"
    try:
        dpm = dpm_path.read_text(encoding="utf-8").strip()
    except OSError:
        dpm = "unknown"
    active_mhz = 0
    max_mhz = 0
    states: list[dict[str, object]] = []
    try:
        lines = Path(sclk_path).read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        match = _STATE_RE.match(line)
        if not match:
            continue
        mhz = int(match.group("mhz"))
        active = bool(match.group("active"))
        states.append({"state": match.group("state"), "mhz": mhz, "active": active})
        max_mhz = max(max_mhz, mhz)
        if active:
            active_mhz = mhz
    return {
        "card": card,
        "dpm_level": dpm,
        "active_sclk_mhz": active_mhz,
        "max_sclk_mhz": max_mhz,
        "states": states,
    }


def read_all() -> list[dict[str, object]]:
    cards = [read_card(p) for p in sorted(glob.glob(_SYSFS_GLOB), key=_card_sort_key)]
    return cards


def format_status(cards: list[dict[str, object]]) -> str:
    if not cards:
        return "no AMD GPU sysfs entries found"
    lines = []
    for card in cards:
        lines.append(
            f"{card['card']}: dpm={card['dpm_level']} "
            f"active_sclk={card['active_sclk_mhz']}MHz max_sclk={card['max_sclk_mhz']}MHz"
        )
    return "\n".join(lines)


def set_level(level: str) -> int:
    if level not in ("high", "auto"):
        print("usage: ./bb gpu-clock status|high|auto", file=sys.stderr)
        return 2
    paths = sorted(glob.glob(_SYSFS_GLOB), key=_card_sort_key)
    if not paths:
        print("no AMD GPU sysfs entries found", file=sys.stderr)
        return 1
    if os.geteuid() != 0:
        print(
            f"`./bb gpu-clock {level}` requires root to write "
            "/sys/class/drm/card*/device/power_dpm_force_performance_level; "
            "rerun with sudo (this host already uses DPM=high by default).",
            file=sys.stderr,
        )
        return 1
    failed = False
    for sclk in paths:
        dev = Path(sclk).parent
        target = dev / "power_dpm_force_performance_level"
        try:
            target.write_text(level + "\n", encoding="utf-8")
            print(f"{dev.parent.name}: power_dpm_force_performance_level <- {level}")
        except OSError as exc:
            print(f"{dev.parent.name}: failed to write {target}: {exc}", file=sys.stderr)
            failed = True
    return 1 if failed else 0
