"""The cat's VM: how big it may be on this PC.

Four ready-made profiles (memory, cores, how often the live picture updates) and a check that
recommends one from the hardware - or none, when the PC is better off without a VM (then the cat
works in background mode on the PC itself).  Custom settings are checked the same way: fine, tight
(works, but the PC may get slow while the VM is busy) or too much.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

MIN_MB = 4096                    # a desktop (Ubuntu, Windows 11) needs at least this
NEED_DISK_GB = 40.0              # the VM's disk (Ubuntu set up, ~25-40 GB) + a VM space with downloads


def vbox_cpus(vm: Any, hw: Any) -> int:
    """Cores for the VM - the profile's, at most half the PC's."""
    cores = max(2, int(getattr(hw, "cores", 4) or 4))
    want = int(getattr(vm, "cpus", 0) or 0) or {"low": 2, "medium": 2, "high": 4, "very_high": 6}.get(
        advise(hw).profile if vm.profile == "auto" else vm.profile, 4)
    return max(1, min(want, cores // 2, 16))


@dataclass(frozen=True)
class Profile:
    key: str
    name: str
    memory_mb: int
    fps: float                   # live picture in the chat: updates per second
    min_cores: int

    @property
    def label(self) -> str:
        return f"{self.name} · {self.memory_mb // 1024} GB"


PROFILES: dict[str, Profile] = {
    "low": Profile("low", "Low", 4096, 1.0, 4),
    "medium": Profile("medium", "Medium", 6144, 1.5, 6),
    "high": Profile("high", "High", 8192, 2.0, 8),
    "very_high": Profile("very_high", "Very high", 16384, 2.0, 12),
}
ORDER = ["low", "medium", "high", "very_high"]


@dataclass
class Advice:
    profile: str | None          # the one that suits this PC (None: no VM - background mode on the PC)
    budget_gb: float             # memory the VM may take without slowing the PC down
    why: str                     # in plain words
    notes: list[str] = field(default_factory=list)


def _keep_gb(ram_gb: float) -> float:
    """Memory Windows and the user's own apps keep for themselves."""
    return max(6.0, ram_gb * 0.35)


def budget_gb(ram_gb: float, reserved_gb: float = 0.0) -> float:
    """How much memory a VM may use: at most half of it, and Windows, the user's apps and the cat's
    local AI model (``reserved_gb``) keep theirs."""
    return max(0.0, min(ram_gb * 0.5, ram_gb - _keep_gb(ram_gb) - reserved_gb))


def advise(hw: Any, reserved_gb: float = 0.0, disk_free_gb: float | None = None) -> Advice:
    """Which profile suits this PC (``hw``: desktop.hardware.Hardware).  ``reserved_gb``: memory the
    local AI model needs while it runs."""
    ram, cores = float(hw.ram_gb), int(hw.cores)
    disk = float(hw.disk_free_gb if disk_free_gb is None else disk_free_gb)
    b = budget_gb(ram, reserved_gb)
    notes = []
    if reserved_gb:
        notes.append(f"{reserved_gb:.0f} GB stay free for the cat's own AI model.")
    if disk < NEED_DISK_GB:
        return Advice(None, b, f"Only {disk:.0f} GB are free on the disk - a VM needs about {NEED_DISK_GB:.0f} GB. "
                               "The cat works in background mode on this PC instead.", notes)
    best = None
    for key in ORDER:
        p = PROFILES[key]
        if p.memory_mb / 1024 <= b + 0.01 and cores >= p.min_cores:
            best = key
    if best is None:
        return Advice(None, b, f"With {ram:.0f} GB memory and {cores} cores a VM would make this PC slow. The cat "
                               "works in background mode on the PC itself - your mouse and keyboard stay yours.", notes)
    p = PROFILES[best]
    return Advice(best, b, f"{ram:.0f} GB memory and {cores} cores: a {p.name} VM ({p.memory_mb // 1024} GB) fits "
                           "with room to spare.", notes)


@dataclass
class Fit:
    verdict: str                 # "fine" | "tight" | "too_much"
    memory_mb: int               # what will really be used (raised to the minimum)
    message: str


def fit(memory_mb: int, hw: Any, reserved_gb: float = 0.0) -> Fit:
    """Do custom settings still fit this PC?"""
    ram = float(hw.ram_gb)
    mb = max(MIN_MB, int(memory_mb))
    gb = mb / 1024
    note = f" (raised to the minimum, {MIN_MB // 1024} GB)" if mb != int(memory_mb) else ""
    hard_max = max(0.0, ram - 4.0 - reserved_gb)
    b = budget_gb(ram, reserved_gb)
    if gb > hard_max:
        return Fit("too_much", mb, f"{gb:g} GB is too much for this PC ({ram:.0f} GB): Windows and your apps would "
                                   f"run out of memory. Up to {max(MIN_MB / 1024, b):.0f} GB is fine here.")
    if gb > b + 0.01:
        return Fit("tight", mb, f"{gb:g} GB{note} works, but your PC may get slow while the VM is busy. "
                                f"Up to {max(MIN_MB / 1024, b):.0f} GB is comfortable here.")
    return Fit("fine", mb, f"{gb:g} GB{note} fits this PC well.")


def resolve(vm: Any, hw: Any, reserved_gb: float = 0.0) -> tuple[int, float, str]:
    """The settings to start the VM with (``vm``: settings.VmConfig): (memory MB, live pictures per
    second, what it is in words)."""
    key = vm.profile
    if key == "auto":
        key = advise(hw, reserved_gb).profile or "low"
    if key == "custom":
        mb = fit(vm.memory_mb or MIN_MB, hw, reserved_gb).memory_mb
        return mb, vm.fps or 1.5, f"Custom · {mb // 1024} GB"
    p = PROFILES.get(key, PROFILES["low"])
    return p.memory_mb, vm.fps or p.fps, p.label
