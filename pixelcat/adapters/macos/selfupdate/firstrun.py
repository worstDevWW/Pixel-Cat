"""What happens at every start, before anything reads a secret (``MacSelfUpdate.prepare_start``).

Order: repair the keychain search list -> integrity self-check (a changed bundle quits here) -> not in
/Applications (or translocated) -> asks the user to drag it there and quits -> first run (our own signature isn't
the local identity: set it up and re-sign ourselves, **never** an invalid bundle) -> a pending update: report
health, receive the data key from the old version.  The re-sign flow is the update flow with our own copy as the
"new version".  If it fails the app still runs (ad-hoc), updates are off and the user is told once; it tries again
at the next start of a new version.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Callable
from pathlib import Path

from ....domain.updates import StartResult
from ....ports.updates import StartUI
from . import bundle, codesig, handoff, health
from .install import Installer, read_json, write_json
from .layout import Context
from .localsign import IdentityUnusable, SigningError, Signer

log = logging.getLogger(__name__)

RELEASES = "https://github.com/worstDevWW/Pixel-Cat/releases"
INTEGRITY_MESSAGE = f"Pixel Cat's files were changed after installation. Download it again from {RELEASES}"
DRAG_MESSAGE = "Drag Pixel Cat into Applications, then open it from there."
SETUP_FAILED = ("Pixel Cat couldn't set up its own signature ({why}). It runs as it is, but can't update itself "
                "or keep its permissions across updates. Download the next version from " + RELEASES)


class StartFlow:
    def __init__(self, ctx: Context, signer: Signer, code: codesig.CodeSigning, installer: Installer,
                 hh: health.Health, store: handoff.KeyStore, set_read_hooks: Callable[[], None]) -> None:
        self.ctx, self.signer, self.code, self.installer, self.health = ctx, signer, code, installer, hh
        self.store = store
        self.set_read_hooks = set_read_hooks         # health phases around the first Keychain read
        self.layout = ctx.layout
        self.adopted: dict | None = None             # the pending record of the update this process is the result of
        self.blocked: str | None = None              # why updates are off this run

    # ------------------------------------------------------------------ the checks
    def integrity(self) -> str | None:
        """None if the bundle on disk is intact (strict, all architectures, nested code, against our own DR)."""
        assert self.ctx.bundle is not None
        own = self.code.own_requirement()
        if own is None:
            return "its signature is missing"
        check = self.code.check_bundle(self.ctx.bundle, own)
        return None if check.ok else check.reason

    def pending(self) -> dict | None:
        doc = read_json(self.layout.pending)
        if doc and str(doc.get("to")) == self.ctx.version and doc.get("old_pid") != os.getpid():
            return doc
        return None

    def resign_failed_for_this_version(self) -> bool:
        doc = read_json(self.layout.resign_failed)
        return bool(doc and doc.get("version") == self.ctx.version)

    # ------------------------------------------------------------------ the start
    def run(self, ui: StartUI) -> StartResult:
        assert self.ctx.bundle is not None
        try:
            self.signer.repair_search_list()
        except SigningError:
            log.warning("couldn't repair the keychain search list", exc_info=True)
        try:
            problem = self.integrity()
        except Exception as exc:  # noqa: BLE001 - fail closed: a bundle that can't be checked isn't trusted
            log.exception("the integrity self-check itself failed")
            problem = f"it couldn't be checked ({exc})"
        if problem:
            log.error("integrity self-check failed: %s", problem)
            return StartResult("exit", INTEGRITY_MESSAGE)
        self.adopted = self.pending()
        if self.adopted:
            self.health.write("started")
        if not bundle.in_install_location(self.ctx.bundle, self.ctx.dev):
            ui.info(DRAG_MESSAGE)
            return StartResult("exit", "")
        own = self.code.own_requirement()
        if not self.signer.is_local(own):
            return self.first_run(ui)
        if self.adopted:
            self.adopt(self.adopted)
        return StartResult("continue", "")

    def first_run(self, ui: StartUI) -> StartResult:
        if self.resign_failed_for_this_version():
            self.blocked = "Pixel Cat couldn't set up its own signature on this Mac, so it can't update itself."
            return StartResult("continue", "")
        ui.progress("Setting up Pixel Cat (one time) …")
        try:
            self.signer.ensure_identity()
            staged = self.installer.stage_from_self(ui)
            self.installer.sign_and_verify(staged, ui)
        except (SigningError, bundle.BundleError, OSError) as exc:
            self.installer.cleanup_staging()
            return self.setup_failed(str(exc), "unusable" if isinstance(exc, IdentityUnusable) else "failed")
        outcome = self.installer.commit(staged, "resign", self.ctx.version, ui, relaunch_on_rollback=False)
        if outcome.status == "healthy":
            return StartResult("exit", "")
        result = self.setup_failed(outcome.message, "rolled_back")
        return StartResult("exit", "") if outcome.relaunched else result   # (the restored app runs: we quit)

    def setup_failed(self, why: str, kind: str) -> StartResult:
        write_json(self.layout.resign_failed, {"version": self.ctx.version, "why": why[:300], "kind": kind})
        self.blocked = "Pixel Cat couldn't set up its own signature on this Mac, so it can't update itself."
        return StartResult("continue", SETUP_FAILED.format(why=why.rstrip(".")))

    # ------------------------------------------------------------------ a pending update
    def adopt(self, pending: dict) -> None:
        """We are the new version: take the data key from the old one if it serves it.  The phase is ``starting_ui``
        (timed); if the first Keychain read really happens (no handoff) it may ask for the login password, and the
        read hooks say ``waiting_for_user`` (no deadline while the user types) just around it."""
        socket = pending.get("socket")
        if isinstance(socket, str) and socket:
            roots = [Path(str(pending.get("install_path") or self.ctx.bundle)),
                     Path(str(pending.get("backup_path") or self.layout.backup))]
            why = handoff.adopt(Path(socket), self.store, self.code, roots)
            if why is None:
                log.info("the old version handed over the data key")
            else:
                log.warning("no key handoff: %s", why)
        self.set_read_hooks()
        self.health.write("starting_ui")

    def user_wait(self, waiting: bool) -> None:
        """A modal question to the user at start (main.py) isn't a hang: no deadline while it is open."""
        if self.adopted is not None:
            self.health.write("waiting_for_user" if waiting else "starting_ui")
