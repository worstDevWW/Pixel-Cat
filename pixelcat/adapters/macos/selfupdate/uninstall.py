"""Uninstalling Pixel Cat from a Mac (A10): the order matters.

autostart off -> ``tccutil reset All <bundle id>`` (while the app is still there: tccd resolves the id through
LaunchServices) -> ``lsregister -u`` -> repair the keychain search list -> delete the Keychain item, the signing
keychain, the update folders and the data folder, and the protected-save marks -> move the app to the Bin.
Without ``delete_data`` (``--uninstall --quiet``) the data folder, its signing keychain and the Keychain item stay,
like the Windows uninstaller's.  The steps before the first deletion (autostart, permissions, LaunchServices) must
work: if one fails nothing has been changed and the app carries on (``nothing_done``); after that a step that fails
is reported and the rest still runs.
"""
from __future__ import annotations

import logging
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from .. import _objc
from ....domain.updates import UninstallResult
from . import bundle
from .layout import Context
from .localsign import SigningError, Signer

log = logging.getLogger(__name__)

TCCUTIL = "/usr/bin/tccutil"


class KeyDeleter(Protocol):
    def delete_key(self) -> None: ...


class Uninstaller:
    def __init__(self, ctx: Context, signer: Signer, store: KeyDeleter, autostart_off: Callable[[], bool],
                 marks_file: Callable[[], Path]) -> None:
        self.ctx, self.signer, self.store = ctx, signer, store
        self.autostart_off, self.marks_file = autostart_off, marks_file

    def run(self, keep_progress_to: Path | None, delete_data: bool = True) -> UninstallResult:
        ctx, layout = self.ctx, self.ctx.layout
        problems: list[str] = []

        def step(name: str, fn: Callable[[], object]) -> None:
            try:
                fn()
            except (OSError, SigningError, bundle.BundleError) as exc:
                log.warning("uninstall: %s failed: %s", name, exc)
                problems.append(f"{name} ({exc})")

        step("turning off start at login", self.autostart_off)
        step("resetting the permissions", self.reset_permissions)
        if ctx.bundle is not None:
            step("unregistering the app", lambda: bundle.unregister(ctx.bundle, strict=True))
        if problems:
            return UninstallResult(False, "Pixel Cat wasn't uninstalled; these steps failed: " + "; ".join(problems),
                                   nothing_done=True)
        step("repairing the keychain list", self.signer.repair_search_list)
        if delete_data:
            step("deleting the Keychain item", self.store.delete_key)
            step("deleting the signing keychain", self.signer.remove_keychain)
        step("deleting the update files", lambda: shutil.rmtree(layout.updates, ignore_errors=True))
        if delete_data:
            step("deleting your data", lambda: shutil.rmtree(layout.data))
            step("deleting the save marks", lambda: self.marks_file().unlink(missing_ok=True))
        if ctx.bundle is not None:
            step("moving the app to the Bin", self.trash_app)
        if problems:
            return UninstallResult(False, "Pixel Cat was uninstalled, but these steps failed: " + "; ".join(problems))
        saved = f" Your progress was saved to {keep_progress_to}." if keep_progress_to else ""
        kept = "" if delete_data else " Your data was kept."
        return UninstallResult(True, "Pixel Cat was uninstalled." + saved + kept)

    def reset_permissions(self) -> None:
        try:
            res = _objc.run([TCCUTIL, "reset", "All", self.ctx.bundle_id], timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise bundle.BundleError(f"tccutil: {exc}") from exc
        if res.returncode != 0:
            raise bundle.BundleError(f"tccutil: {(res.stderr or '').strip()[-200:]}")

    def trash_app(self) -> None:
        assert self.ctx.bundle is not None
        url = _objc.FN.NSURL.fileURLWithPath_(str(self.ctx.bundle))
        ok, _, error = _objc.FN.NSFileManager.defaultManager().trashItemAtURL_resultingItemURL_error_(url, None, None)
        if not ok:
            raise OSError(f"{error}")
