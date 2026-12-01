"""Self-update port: a platform that can replace the running app with a newer, signed one (macOS bundle).

The core checks the signed feed, downloads and verifies the disk image (``pixelcat.updates``); the platform
installs it (``install``).  Standard library and the domain only.
"""
from __future__ import annotations

from pathlib import Path
from typing import Protocol

from ..domain.updates import InstallResult, Release, StartResult, UninstallResult


class ProgressUI(Protocol):
    """What an install step may show; safe to call from any thread (the core hops to the GUI thread)."""

    def progress(self, text: str) -> None: ...
    def info(self, text: str) -> None: ...
    def ask(self, text: str, choices: list[str]) -> str: ...       # blocks; returns one of ``choices``


class StartUI(ProgressUI, Protocol):
    """Same, before the app's windows exist (``prepare_start``)."""


class SelfUpdatePort(Protocol):
    def supported(self) -> bool: ...                 # this build can update itself
    def blocked_reason(self) -> str | None: ...      # why updating is off right now (shown on a manual check)
    def current_version(self) -> str: ...
    def arch(self) -> str: ...                       # "arm64" / "x86_64"
    def prepare_start(self, ui: StartUI) -> StartResult: ...   # before any secret is read; "exit": quit at once
    def started(self) -> None: ...                   # the UI is up
    def user_wait(self, waiting: bool) -> None: ...  # a modal question is open at start: no deadline meanwhile
    def install(self, release: Release, dmg: Path, ui: ProgressUI) -> InstallResult: ...   # blocking
    def uninstall(self, keep_progress_to: Path | None) -> UninstallResult: ...


class NoUpdates:
    """A platform without self-update (Windows, source runs, the null adapter): nothing happens."""

    def supported(self) -> bool:
        return False

    def blocked_reason(self) -> str | None:
        return "This build can't update itself."

    def current_version(self) -> str:
        return ""

    def arch(self) -> str:
        return ""

    def prepare_start(self, ui: StartUI) -> StartResult:
        return StartResult("continue")

    def started(self) -> None:
        pass

    def user_wait(self, waiting: bool) -> None:
        pass

    def install(self, release: Release, dmg: Path, ui: ProgressUI) -> InstallResult:
        return InstallResult("failed", self.blocked_reason() or "")

    def uninstall(self, keep_progress_to: Path | None) -> UninstallResult:
        return UninstallResult(False, self.blocked_reason() or "", nothing_done=True)


NO_UPDATES: SelfUpdatePort = NoUpdates()
