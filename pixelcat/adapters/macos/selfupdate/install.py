"""Installing a new version (or our own re-signed copy) in place, with a health check and a rollback.

Flow (see ``Installer.commit``): stage -> sign -> verify -> copy the data next to the backup -> swap (backup ->
backup.prev, installed -> backup, staged -> installed; backup.prev is deleted once the new version is healthy, a
rollback puts it back as the backup) -> pending file -> start the key
handoff server -> release the single-instance lock -> ``open -n`` -> wait for the new process's health phases ->
healthy: done / unhealthy: kill it, verify the backup, move the new bundle away as ``<name>-<ver>.failed``, restore
the backup by ``os.rename`` and the data copy, reclaim the Keychain item, remember the failed version, relaunch
the restored app (``open -n``, see ``RELAUNCH_AFTER_ROLLBACK``).  Backups and failed bundles have no ``.app`` extension (LaunchServices ignores
them); staging is under ``staging.noindex``.  Exactly one backup (the previous version) and one failed bundle.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import signal
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from .. import _objc
from ....domain.updates import FeedError, InstallResult, Release, Version
from ....ports.updates import ProgressUI
from . import bundle, codesig, handoff, health
from .layout import Context
from .localsign import IdentityUnusable, SigningError, Signer

log = logging.getLogger(__name__)

DATA_FILES = ("save.dat", "save.bak", "keys.dat", "config.json")
DATA_DIRS = ("chats",)
OPEN = "/usr/bin/open"
PS = "/bin/ps"
MANIFEST = "manifest.json"
# After a rollback the restored app is NOT started again: the running process carries on (the restore is a rename,
# so its files are the ones back in place) and the instance lock is ours again.  Set True if the core quits after
# a "rolled_back" result: then the restored app is relaunched (``open -n``) with the lock released.
RELAUNCH_AFTER_ROLLBACK = False
# The dev channel passes these (if set) to the instance it starts with ``open -n``, which LaunchServices would
# otherwise start without them: that is what lets the headless end-to-end test drive a whole update.  A release
# build never forwards anything.
DEV_FORWARDED_ENV = ("PIXELCAT_TEST_KEYCHAIN", "PIXELCAT_DEV_INSTALL_DIR", "PIXELCAT_UPDATE_FEED",
                     "PIXELCAT_NO_PROMPTS", "PIXELCAT_E2E_AUTO_INSTALL", "PIXELCAT_UPDATE_CHECK_DELAY", "QT_QPA_PLATFORM")


def forwarded_env(dev: bool, environ: Mapping[str, str] | None = None) -> list[str]:
    """``open --env`` arguments for the instance this one starts: only on the dev channel, only what is set."""
    if not dev:
        return []
    environ = os.environ if environ is None else environ
    return [arg for name in DEV_FORWARDED_ENV if name in environ for arg in ("--env", f"{name}={environ[name]}")]


class FailedVersions(Protocol):
    def remember(self, version: str) -> None: ...


class KeyStore(handoff.KeyStore, Protocol):
    pass


class Host:
    """The outside world of an install: programs, processes, the single-instance lock, the clock."""

    def __init__(self, release_lock: Callable[[], None] | None = None,
                 acquire_lock: Callable[[], bool] | None = None, dev: bool = False) -> None:
        self.dev = dev
        self.release_lock = release_lock or (lambda: None)
        self.acquire_lock = acquire_lock or (lambda: True)
        self.sleep: Callable[[float], None] = time.sleep
        self.clock: Callable[[], float] = time.monotonic
        self.phase_seconds = health.PHASE_SECONDS

    def open_app(self, app: Path) -> None:
        """Start a new instance through LaunchServices (so it is its own permission holder)."""
        try:
            res = _objc.run([OPEN, "-n", *forwarded_env(self.dev), str(app)], timeout=60)
        except OSError as exc:
            raise bundle.BundleError(f"couldn't start {app.name}: {exc}") from exc
        if res.returncode != 0:
            raise bundle.BundleError(f"couldn't start {app.name}: {(res.stderr or '').strip()[-200:]}")

    def pids_of(self, app: Path) -> list[int]:
        prefix = str(app / "Contents" / "MacOS") + "/"
        try:
            out = _objc.run([PS, "-axww", "-o", "pid=,command="], timeout=15).stdout or ""
        except OSError:
            return []
        pids = []
        for line in out.splitlines():
            pid, _, command = line.strip().partition(" ")
            if pid.isdigit() and command.strip().startswith(prefix) and int(pid) != os.getpid():
                pids.append(int(pid))
        return pids

    def alive(self, pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def kill_app(self, app: Path) -> None:
        pids = self.pids_of(app)
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for pid in pids:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, sig)
            self.sleep(1.5)
            pids = [p for p in pids if self.alive(p)]
            if not pids:
                return


@dataclass(frozen=True)
class Outcome:
    status: Literal["healthy", "rolled_back", "failed"]
    message: str = ""
    relaunched: bool = False        # "rolled_back" and the restored app was started again: the caller must quit


class SwapFailed(OSError):
    pass


def write_json(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def read_json(path: Path) -> dict | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


class Installer:
    def __init__(self, ctx: Context, signer: Signer, code: codesig.CodeSigning, store: KeyStore,
                 host: Host | None = None, failed: FailedVersions | None = None) -> None:
        if ctx.bundle is None:
            raise ValueError("no bundle to install over")
        self.ctx, self.signer, self.code, self.store = ctx, signer, code, store
        self.host = host or Host()
        if failed is None:
            from ....updates import failed as core_failed
            failed = core_failed
        self.failed = failed
        self.layout = ctx.layout
        self.install = ctx.bundle

    # ------------------------------------------------------------------ staging
    def _work_dir(self) -> Path:
        self.layout.staging.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="s-", dir=self.layout.staging))
        os.chmod(work, 0o700)
        return work

    def cleanup_staging(self) -> None:
        """Remove every staging folder (and unregister the staged apps).  Nothing here is needed after a swap."""
        if not self.layout.staging.is_dir():
            return
        for work in self.layout.staging.iterdir():
            mnt = work / "mnt"
            if os.path.ismount(mnt):
                with contextlib.suppress(bundle.BundleError):
                    bundle.detach(mnt)
            for app in work.glob("app/*.app"):
                bundle.unregister(app)
            shutil.rmtree(work, ignore_errors=True)

    def stage_from_dmg(self, dmg: Path, version: str, ui: ProgressUI) -> Path:
        work = self._work_dir()
        ui.progress("Opening the update …")
        with bundle.mounted(dmg, work / "mnt") as volume:
            source = bundle.app_in(volume)
            staged = work / "app" / self.install.name
            staged.parent.mkdir()
            ui.progress("Copying the new version …")
            bundle.ditto(source, staged)
        bundle.check_info(staged, self.ctx.bundle_id, version)
        try:
            if not Version(version) > Version(self.ctx.version):
                raise bundle.BundleError(f"version {version} isn't newer than {self.ctx.version}")
        except FeedError as exc:
            raise bundle.BundleError(str(exc)) from exc
        return staged

    def stage_from_self(self, ui: ProgressUI) -> Path:
        work = self._work_dir()
        ui.progress("Copying Pixel Cat …")
        staged = work / "app" / self.install.name
        staged.parent.mkdir()
        bundle.ditto(self.install, staged)
        return staged

    def sign_and_verify(self, staged: Path, ui: ProgressUI) -> None:
        bundle.strip_quarantine(staged)
        ui.progress("Signing …")
        identity = self.signer.sign_bundle(staged, progress=ui.progress)
        ui.progress("Checking the signature …")
        check = self.signer.verify_bundle(staged, identity.sha1)
        if check.ok:
            check = self.code.check_bundle(staged)
        if not check.ok:
            raise SigningError(f"the new copy didn't pass the check: {check.reason}")

    # ------------------------------------------------------------------ the data copy
    def copy_data(self) -> None:
        """Copy the user's data next to the backup (restored if the new version fails)."""
        data = self.layout.data
        target = self.layout.backup_data
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True)
        files = [n for n in DATA_FILES if (data / n).is_file()]
        dirs = [n for n in DATA_DIRS if (data / n).is_dir()]
        for name in files:
            shutil.copy2(data / name, target / name)
        for name in dirs:
            shutil.copytree(data / name, target / name, symlinks=True)
        write_json(target / MANIFEST, {"files": files, "dirs": dirs})

    def restore_data(self) -> None:
        source = self.layout.backup_data
        manifest = read_json(source / MANIFEST)
        if manifest is None:
            return
        data = self.layout.data
        for name in DATA_FILES:
            if name in manifest.get("files", []):
                tmp = data / f".{name}.restore"
                shutil.copy2(source / name, tmp)
                os.replace(tmp, data / name)                # (never a half-written file)
            else:
                (data / name).unlink(missing_ok=True)       # the new version made it: it wasn't there before
        for name in DATA_DIRS:
            if name in manifest.get("dirs", []):
                tmp, old = data / f".{name}.restore", data / f".{name}.old"
                shutil.rmtree(tmp, ignore_errors=True)
                shutil.copytree(source / name, tmp, symlinks=True)
                shutil.rmtree(old, ignore_errors=True)
                if (data / name).exists():
                    os.rename(data / name, old)
                os.rename(tmp, data / name)
                shutil.rmtree(old, ignore_errors=True)
            else:
                shutil.rmtree(data / name, ignore_errors=True)

    # ------------------------------------------------------------------ the swap
    def swap(self, staged: Path) -> None:
        """backup -> backup.prev, installed -> backup, staged -> installed.  backup.prev stays until the new version
        is healthy (:meth:`commit`; a rollback makes it the backup again).  Raises SwapFailed with everything put
        back."""
        backup, prev = self.layout.backup_app(self.install), self.layout.previous_backup_app(self.install)
        self.layout.backup.mkdir(parents=True, exist_ok=True)
        step = "making room for the backup"
        try:
            if backup.exists():
                bundle.remove(prev)
                os.rename(backup, prev)
            step = "backing up the installed version"
            bundle.move(self.install, backup)
            step = "putting the new version in place"
            bundle.move(staged, self.install)
        except OSError as exc:
            with contextlib.suppress(OSError):
                if not self.install.exists() and backup.exists():
                    bundle.move(backup, self.install)
                if prev.exists() and not backup.exists():
                    os.rename(prev, backup)
            raise SwapFailed(exc.errno, f"{step}: {exc.strerror or exc}") from exc

    # ------------------------------------------------------------------ the whole commit
    def commit(self, staged: Path, kind: Literal["update", "resign"], to_version: str,
               ui: ProgressUI, relaunch_on_rollback: bool = RELAUNCH_AFTER_ROLLBACK) -> Outcome:
        """Swap ``staged`` in and start it.  Healthy: the caller quits.  Rolled back: the restored app was
        relaunched (``relaunch_on_rollback``) and the caller quits, or the caller carries on (it runs the restored
        bundle's inodes) and the lock is ours again.  Failed before the swap: nothing changed."""
        layout, install = self.layout, self.install
        try:
            self.copy_data()
            self.swap(staged)
        except SwapFailed as exc:
            self.cleanup_staging()
            return Outcome("failed", f"The new version couldn't be put in place ({exc}). Nothing was changed.")
        except OSError as exc:
            self.cleanup_staging()
            return Outcome("failed", f"Couldn't copy your data first ({exc}). Nothing was changed.")
        server = None
        if kind == "update":
            server, why = handoff.start_server(install, self.store, self.code)
            if server is None:
                log.info("no key handoff: %s", why)
        pending = {"kind": kind, "from": self.ctx.version, "to": to_version, "ts": time.time(),
                   "old_pid": os.getpid(), "install_path": str(install),
                   "backup_path": str(layout.backup_app(install)),
                   "socket": str(server.path) if server is not None else None}
        write_json(layout.pending, pending)
        layout.health.unlink(missing_ok=True)
        ui.progress("Starting the new version …")
        self.host.release_lock()
        verdict = health.Verdict(False, "")
        try:
            self.host.open_app(install)
            verdict = health.wait_healthy(lambda: health.read_health(layout.health), to_version, os.getpid(),
                                          self.host.alive, self.host.clock, self.host.sleep,
                                          self.host.phase_seconds)
        except bundle.BundleError as exc:
            verdict = health.Verdict(False, str(exc))
        if verdict.healthy:
            if server is not None:
                server.stop()
            bundle.remove(layout.previous_backup_app(install))
            self.cleanup_staging()
            return Outcome("healthy")
        log.warning("the new version isn't healthy: %s", verdict.reason)
        return self.rollback(kind, to_version, verdict.reason, server, relaunch_on_rollback)

    # ------------------------------------------------------------------ the rollback
    def rollback(self, kind: str, version: str, reason: str, server: handoff.Server | None,
                 relaunch: bool) -> Outcome:
        layout, install = self.layout, self.install
        backup, prev = layout.backup_app(install), layout.previous_backup_app(install)
        self.host.kill_app(install)
        try:
            if server is not None:
                server.stop()
            check = (self.code.check_bundle(backup, self.code.own_requirement())
                     if backup.is_dir() else codesig.Check(False, "the backup is gone"))
            if not check.ok:      # nothing is moved: the broken new version stays, the old one runs on
                self.host.acquire_lock()
                layout.pending.unlink(missing_ok=True)
                return Outcome("failed", f"The new version didn't start, and the backup of the old one failed its "
                                         f"check ({check.reason}). Download Pixel Cat again from its web page.")
            shutil.rmtree(layout.failed, ignore_errors=True)
            layout.failed.mkdir(parents=True, exist_ok=True)
            bundle.move(install, layout.failed_app(install, version))
            renamed = bundle.move(backup, install)         # os.rename: the same files that were running
            if prev.exists() and not backup.exists():
                os.rename(prev, backup)                    # one backup again: the version before the old one
        except OSError as exc:
            self.host.acquire_lock()
            layout.pending.unlink(missing_ok=True)
            where = f" Its copy is in {backup.parent}." if backup.exists() else ""
            return Outcome("failed", f"The new version didn't start and the old one couldn't be put back ({exc})."
                                     f"{where} Download Pixel Cat again from its web page.")
        note = ""
        try:
            self.restore_data()
        except OSError as exc:
            log.warning("couldn't restore the data after the rollback", exc_info=True)
            note = f" Your data couldn't be fully restored ({exc}); a copy is in {layout.backup_data}."
        if kind == "update":
            self.failed.remember(version)
            self._reclaim_key()
        layout.pending.unlink(missing_ok=True)
        layout.health.unlink(missing_ok=True)
        self.cleanup_staging()
        message = f"Version {version} didn't start properly ({reason}), so Pixel Cat went back to the old version." \
            + note
        # The running process carries on only if the restore was a rename (its files are the ones back in place).
        # A copy (another volume) leaves it with deleted files: then the restored app is started and this one quits.
        relaunch = relaunch or not renamed
        if relaunch:
            try:
                self.host.open_app(install)
            except bundle.BundleError as exc:
                self.host.acquire_lock()
                return Outcome("failed", f"{message} It couldn't be started again ({exc}): please open it yourself.")
        else:
            self.host.acquire_lock()
        return Outcome("rolled_back", message, relaunched=relaunch)

    def _reclaim_key(self) -> None:
        """The new version may have re-written the Keychain item: write it again as the old version (which is
        what runs again) so reading it doesn't ask for the login password."""
        try:
            key = self.store.export_key()
            if key is not None:
                self.store.adopt_key(key)
        except OSError:
            log.warning("couldn't reclaim the Keychain item", exc_info=True)

    # ------------------------------------------------------------------ the update
    def run_update(self, release: Release, dmg: Path, ui: ProgressUI) -> InstallResult:
        try:
            own = self.code.own_requirement()
            if not self.signer.is_local(own):
                return InstallResult("failed", "This copy of Pixel Cat isn't set up to update itself yet.")
            staged = self.stage_from_dmg(dmg, release.version, ui)
            self.sign_and_verify(staged, ui)
            if self.code.bundle_requirement(staged) != own:
                raise SigningError("the new version would have another identity than this one")
        except IdentityUnusable as exc:
            self.cleanup_staging()
            return InstallResult("failed", f"Pixel Cat can't update itself: {exc}. Download it again from its web "
                                           "page to get the new version.")
        except (SigningError, bundle.BundleError, OSError) as exc:
            self.cleanup_staging()
            return InstallResult("failed", f"The update couldn't be prepared: {exc}")
        outcome = self.commit(staged, "update", release.version, ui, RELAUNCH_AFTER_ROLLBACK)
        if outcome.status == "healthy":
            return InstallResult("relaunched", f"Pixel Cat is now version {release.version}.")
        if outcome.status == "rolled_back" and outcome.relaunched:
            return InstallResult("relaunched", outcome.message)      # the restored app runs: the caller quits
        return InstallResult("rolled_back" if outcome.status == "rolled_back" else "failed", outcome.message)
