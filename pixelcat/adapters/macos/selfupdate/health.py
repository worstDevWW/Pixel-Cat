"""The new version's heartbeat for the old one: ``updates/health.json`` = ``{version, pid, phase, t}``.

Phases, in order: ``started`` (the Qt app exists and the integrity self-check passed) -> ``waiting_for_user`` (only
around a Keychain read that may ask for the login password: no handoff happened and an item may exist) ->
``starting_ui`` -> ``ui_up`` (healthy).  The old version waits :data:`PHASE_SECONDS` for each phase to change
(the deadline restarts on every change) and for as long as the new process lives while it waits for the user:
a password prompt can never cause a rollback, but a crash or a hang in load_state / the UI does.
"""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PHASES = ("started", "waiting_for_user", "starting_ui", "ui_up")
PHASE_SECONDS = 45.0
POLL_SECONDS = 0.25


class Health:
    """Writes the heartbeat (the new process) and reads it (either side)."""

    def __init__(self, path: Path, version: str, clock: Callable[[], float] = time.time) -> None:
        self.path, self.version, self.clock = path, version, clock
        self.phase: str | None = None

    def write(self, phase: str) -> None:
        if self.phase == "ui_up":
            return                                   # (a late "starting_ui" must not undo "ui_up")
        self.phase = phase
        doc = {"version": self.version, "pid": os.getpid(), "phase": phase, "t": self.clock()}
        tmp = ""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=self.path.name + ".", dir=self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(doc, f)
            os.replace(tmp, self.path)
        except OSError:
            if tmp:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)

    def read(self) -> dict[str, Any] | None:
        return read_health(self.path)


def read_health(path: Path) -> dict[str, Any] | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    ok = isinstance(doc, dict) and isinstance(doc.get("pid"), int) and doc.get("phase") in PHASES
    return doc if ok else None


@dataclass(frozen=True)
class Verdict:
    healthy: bool
    reason: str = ""


def wait_healthy(read: Callable[[], dict[str, Any] | None], version: str, own_pid: int,
                 alive: Callable[[int], bool], clock: Callable[[], float], sleep: Callable[[float], None],
                 phase_seconds: float = PHASE_SECONDS) -> Verdict:
    """Wait for the new process of ``version`` (not ``own_pid``) to reach ``ui_up``."""
    seen: tuple[int, str] | None = None
    changed = clock()
    while True:
        doc = read()
        if doc is not None and str(doc.get("version")) == version and doc["pid"] != own_pid:
            key = (doc["pid"], doc["phase"])
            if key != seen:
                seen, changed = key, clock()
            if doc["phase"] == "ui_up":
                return Verdict(True)
            if not alive(doc["pid"]):
                return Verdict(False, "the new version quit before it was up")
            if doc["phase"] == "waiting_for_user":
                sleep(POLL_SECONDS)                   # no deadline while the user may be typing a password
                continue
        if clock() - changed > phase_seconds:
            return Verdict(False, "the new version didn't come up in time"
                           + (f" (it stopped at {seen[1]})" if seen else " (it never started)"))
        sleep(POLL_SECONDS)
