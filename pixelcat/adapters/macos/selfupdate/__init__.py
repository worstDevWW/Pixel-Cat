"""Self-update, local self-signing and the integrity self-check of the macOS app bundle: ``MacSelfUpdate`` is the
platform's :class:`~pixelcat.ports.updates.SelfUpdatePort`.

Only a bundled app in /Applications or ~/Applications, started as the default instance, updates itself; a source
run (or ``PIXELCAT_INSTANCE``) is unsupported and behaves as it always did.  Everything that touches the system is
in the modules next to this one (and behind ``_objc``), so tests fake it.
"""
from __future__ import annotations

import logging
import os
import platform as _platform
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ....domain.updates import InstallResult, Release, StartResult, UninstallResult
from ....ports.updates import ProgressUI, StartUI
from .. import keychain
from . import bundle, codesig, eject, health
from .firstrun import StartFlow
from .install import Host, Installer
from .layout import Context, Layout
from .localsign import Signer, common_name
from .uninstall import Uninstaller

log = logging.getLogger(__name__)

NOT_SUPPORTED = "This build can't update itself."


def _in_thread(job: Callable[[], None]) -> None:
    threading.Thread(target=job, name="eject-install-image", daemon=True).start()


class Keys:
    """The data-key store as the self-update uses it: ``MacSecretStore`` plus its self-update functions."""

    def __init__(self, store: Any) -> None:
        self._store = store

    def protect(self, data: bytes) -> bytes:
        return self._store.protect(data)

    def unprotect(self, blob: bytes) -> bytes:
        return self._store.unprotect(blob)

    def key_exists(self) -> bool:
        return keychain.key_exists(self._store)

    def export_key(self) -> bytes | None:
        return keychain.export_key(self._store)

    def adopt_key(self, key: bytes) -> None:
        keychain.adopt_key(self._store, key)

    def delete_key(self) -> None:
        keychain.delete_key(self._store)

    def set_read_hooks(self, hooks: Any) -> None:
        keychain.set_read_hooks(self._store, hooks)


class MacSelfUpdate:
    def __init__(self, store: Any, release_lock: Callable[[], None] | None = None,
                 acquire_lock: Callable[[], bool] | None = None, autostart_off: Callable[[], bool] | None = None,
                 marks_file: Callable[[], Path] | None = None, host: Host | None = None,
                 ctx: Context | None = None, code: codesig.CodeSigning | None = None,
                 background: Callable[[Callable[[], None]], None] | None = None) -> None:
        self._store = store if hasattr(store, "export_key") else Keys(store)
        self._code = code
        self._release, self._acquire = release_lock, acquire_lock
        self._autostart_off = autostart_off or (lambda: True)
        self._marks_file = marks_file
        self._host = host
        self._ctx: Context | None = ctx
        self._background = background or _in_thread
        self._parts: tuple[Signer, codesig.CodeSigning, Installer, health.Health, StartFlow] | None = None

    # ------------------------------------------------------------------ what this copy is
    @property
    def _context(self) -> Context:
        if self._ctx is None:
            from .... import paths
            from ....updates import buildinfo

            own = bundle.own_bundle()
            info = bundle.read_info(own) if own is not None else None
            if info is not None:
                version, bundle_id = info.version, buildinfo.bundle_id() or info.bundle_id
            else:
                from .... import __version__ as version
                bundle_id = buildinfo.bundle_id() or ""
            self._ctx = Context(Layout(paths.data_dir()), own, bundle_id, version, buildinfo.is_dev())
        return self._ctx

    def _parts_(self) -> tuple[Signer, codesig.CodeSigning, Installer, health.Health, StartFlow]:
        if self._parts is None:
            ctx = self._context
            code = self._code or codesig.CodeSigning()
            signer = Signer(ctx.layout.signing, common_name(ctx.dev), self._store, code)
            host = self._host or Host(self._release, self._acquire, ctx.dev)
            installer = Installer(ctx, signer, code, self._store, host)
            hh = health.Health(ctx.layout.health, ctx.version)

            def read_hooks() -> None:
                self._store.set_read_hooks((lambda: hh.write("waiting_for_user"), lambda: hh.write("starting_ui")))
            flow = StartFlow(ctx, signer, code, installer, hh, self._store, read_hooks)
            self._parts = (signer, code, installer, hh, flow)
        return self._parts

    # ------------------------------------------------------------------ the port
    def supported(self) -> bool:
        return self._context.bundle is not None and not os.environ.get("PIXELCAT_INSTANCE") and bool(self._context.bundle_id)

    def blocked_reason(self) -> str | None:
        if not self.supported():
            return NOT_SUPPORTED
        signer, _, _, _, flow = self._parts_()
        if flow.blocked:
            return flow.blocked
        assert self._context.bundle is not None
        if not bundle.in_install_location(self._context.bundle, self._context.dev):
            return "Pixel Cat can only update itself when it is in the Applications folder."
        if signer.metadata() is not None and not signer.keychain.exists():
            return "Pixel Cat's signing key is gone, so it can't update itself. Download the new version instead."
        return None

    def current_version(self) -> str:
        return self._context.version

    def arch(self) -> str:
        return _platform.machine() or "arm64"

    def prepare_start(self, ui: StartUI) -> StartResult:
        if not self.supported():
            return StartResult("continue")
        try:
            return self._parts_()[4].run(ui)
        except ImportError:
            log.warning("self-update is off: pyobjc's Security module is missing", exc_info=True)
        except Exception:  # noqa: BLE001 - a bug here must never keep the cat from starting
            log.exception("the start checks failed")
        self._parts_()[4].blocked = "Pixel Cat couldn't run its start-up checks, so it can't update itself."
        return StartResult("continue")

    def started(self) -> None:
        if not self.supported():
            return
        try:
            signer, _, installer, hh, flow = self._parts_()
            hh.write("ui_up")
            if flow.adopted is not None:
                installer.layout.pending.unlink(missing_ok=True)
                installer.cleanup_staging()
                bundle.remove(installer.layout.previous_backup_app(installer.install))   # (a leftover of the update)
                flow.adopted = None
            signer.seal_password()
        except Exception:  # noqa: BLE001
            log.exception("finishing the start failed")
        self._eject_install_image()

    def _eject_install_image(self) -> None:
        """Close the dmg the app was dragged out of (off the start's path)."""
        ctx = self._context
        if ctx.bundle is None or not bundle.in_install_location(ctx.bundle, ctx.dev):
            return
        try:
            self._background(lambda: eject.eject_install_images(ctx))
        except Exception:  # noqa: BLE001
            log.exception("couldn't start ejecting the install disk image")

    def user_wait(self, waiting: bool) -> None:
        if self.supported() and self._parts is not None:
            self._parts[4].user_wait(waiting)

    def install(self, release: Release, dmg: Path, ui: ProgressUI) -> InstallResult:
        reason = self.blocked_reason()
        if reason:
            return InstallResult("failed", reason)
        return self._parts_()[2].run_update(release, dmg, ui)

    def uninstall(self, keep_progress_to: Path | None) -> UninstallResult:
        return self._uninstall(keep_progress_to, True)

    def _uninstall(self, keep_progress_to: Path | None, delete_data: bool) -> UninstallResult:
        from .. import storage

        if self.supported():
            signer = self._parts_()[0]
        else:
            ctx = self._context
            signer = Signer(ctx.layout.signing, common_name(ctx.dev), self._store)
        marks = self._marks_file or storage.marks_file
        return Uninstaller(self._context, signer, self._store, self._autostart_off, marks).run(keep_progress_to,
                                                                                               delete_data)


def uninstall_app(updates: MacSelfUpdate, keep_progress_to: Path | None, delete_data: bool) -> UninstallResult:
    """The uninstall flow; without ``delete_data`` the data folder, the signing keychain and the Keychain item stay
    (``--uninstall --quiet``).  (A function: the port's ``uninstall`` has no such argument.)"""
    return updates._uninstall(keep_progress_to, delete_data)
