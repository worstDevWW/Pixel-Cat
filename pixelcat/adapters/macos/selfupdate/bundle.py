"""Bundle chores: mounting a disk image, copying and moving bundles, quarantine, Info.plist checks, LaunchServices
registration, and where this copy of the app lives (translocation, the install locations).

Programs run through ``_objc.run`` (tests fake it); nothing is ever passed through a shell.
"""
from __future__ import annotations

import contextlib
import errno
import logging
import os
import plistlib
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .. import _objc

log = logging.getLogger(__name__)

HDIUTIL = "/usr/bin/hdiutil"
DITTO = "/usr/bin/ditto"
XATTR = "/usr/bin/xattr"
LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/"
              "Support/lsregister")
DEV_INSTALL_ENV = "PIXELCAT_DEV_INSTALL_DIR"


class BundleError(RuntimeError):
    """A bundle chore failed; the message says which."""


@dataclass(frozen=True)
class Info:
    bundle_id: str
    version: str
    executable: str


def _run(argv: list[str], timeout: float, what: str) -> str:
    try:
        res = _objc.run(argv, timeout=timeout)
    except OSError as exc:
        raise BundleError(f"{what}: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise BundleError(f"{what} didn't finish in {timeout:.0f} s") from exc
    if res.returncode != 0:
        raise BundleError(f"{what} failed: {(res.stderr or res.stdout or '').strip()[-300:]}")
    return res.stdout or ""


def read_info(app: Path) -> Info:
    try:
        data = plistlib.loads((app / "Contents" / "Info.plist").read_bytes())
    except (OSError, ValueError) as exc:        # (plistlib.InvalidFileException is a ValueError)
        raise BundleError(f"{app.name} has no readable Info.plist") from exc
    bundle_id, version = data.get("CFBundleIdentifier"), data.get("CFBundleShortVersionString")
    if not isinstance(bundle_id, str) or not isinstance(version, str):
        raise BundleError(f"{app.name}'s Info.plist has no bundle id or version")
    executable = data.get("CFBundleExecutable")
    return Info(bundle_id, version, executable if isinstance(executable, str) else "")


def check_info(app: Path, bundle_id: str, version: str) -> Info:
    """The staged bundle must be ours (same bundle id) and exactly the version that was announced."""
    info = read_info(app)
    if info.bundle_id != bundle_id:
        raise BundleError(f"the update is for another app ({info.bundle_id})")
    if info.version != version:
        raise BundleError(f"the update is version {info.version}, not the announced {version}")
    return info


# ------------------------------------------------------------------ disk images
def attach(dmg: Path, mountpoint: Path) -> None:
    mountpoint.mkdir(parents=True, exist_ok=True)
    _run([HDIUTIL, "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", str(mountpoint), str(dmg)],
         120, "mounting the disk image")


def detach(mountpoint: Path) -> None:
    try:
        _run([HDIUTIL, "detach", str(mountpoint)], 60, "unmounting the disk image")
    except BundleError:
        _run([HDIUTIL, "detach", "-force", str(mountpoint)], 60, "unmounting the disk image")


def attached_mounts() -> list[Path]:
    """The mount points of every attached disk image (``hdiutil info -plist``)."""
    try:
        info = plistlib.loads(_run([HDIUTIL, "info", "-plist"], 30, "listing the disk images").encode("utf-8"))
    except ValueError as exc:
        raise BundleError("the list of disk images is unreadable") from exc
    mounts: list[Path] = []
    for image in info.get("images", []) if isinstance(info, dict) else []:
        for entity in image.get("system-entities", []) if isinstance(image, dict) else []:
            point = entity.get("mount-point") if isinstance(entity, dict) else None
            if isinstance(point, str) and point:
                mounts.append(Path(point))
    return mounts


def detach_idle(mountpoint: Path) -> None:
    """Eject a disk image, never with force: if something still uses it, BundleError and it stays."""
    _run([HDIUTIL, "detach", str(mountpoint)], 60, "unmounting the disk image")


@contextlib.contextmanager
def mounted(dmg: Path, mountpoint: Path) -> Iterator[Path]:
    try:
        attach(dmg, mountpoint)
    except BundleError:
        if os.path.ismount(mountpoint):         # it did mount, but hdiutil's answer was lost or came too late
            with contextlib.suppress(BundleError):
                detach(mountpoint)
        raise
    try:
        yield mountpoint
    finally:
        try:
            detach(mountpoint)
        except BundleError:
            log.warning("couldn't unmount %s", mountpoint, exc_info=True)


def app_in(volume: Path) -> Path:
    """The one ``.app`` at the top of a mounted disk image."""
    apps = sorted(p for p in volume.glob("*.app") if p.is_dir() and not p.is_symlink())
    if len(apps) != 1:
        raise BundleError("the disk image doesn't hold exactly one app")
    return apps[0]


# ------------------------------------------------------------------ files
def ditto(src: Path, dst: Path) -> None:
    _run([DITTO, str(src), str(dst)], 600, "copying the app")


def strip_quarantine(path: Path) -> None:
    """A copy made from a download carries ``com.apple.quarantine``: Gatekeeper would ask about it again."""
    _run([XATTR, "-dr", "com.apple.quarantine", str(path)], 120, "removing the quarantine flag")


def move(src: Path, dst: Path) -> bool:
    """``os.rename``; across volumes (EXDEV) a ditto and a delete.  True if it was a rename (a running process
    keeps its files), False if the bundle was copied.  Raises OSError."""
    try:
        os.rename(src, dst)
        return True
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    try:
        ditto(src, dst)
    except BundleError as exc:
        shutil.rmtree(dst, ignore_errors=True)
        raise OSError(errno.EIO, str(exc), str(dst)) from exc
    shutil.rmtree(src)
    return False


def remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def unregister(path: Path, strict: bool = False) -> None:
    """Forget a bundle in LaunchServices (a staged or backed-up copy must not stay registered).  ``strict``: raise
    BundleError if it didn't work."""
    try:
        _run([LSREGISTER, "-u", str(path)], 30, "unregistering the app")
    except BundleError:
        if strict:
            raise


def registered_paths(bundle_id: str) -> list[Path]:
    """Where LaunchServices knows an app with this bundle id (empty if it can't be asked)."""
    try:
        workspace = _objc.AK.NSWorkspace.sharedWorkspace()
        urls = workspace.URLsForApplicationsWithBundleIdentifier_(bundle_id) or []
        return [Path(str(url.path())) for url in urls]
    except Exception:  # noqa: BLE001 - pyobjc missing or the call unavailable on this macOS
        log.debug("couldn't ask LaunchServices for %s", bundle_id, exc_info=True)
        return []


# ------------------------------------------------------------------ this copy
def own_bundle() -> Path | None:
    """The ``.app`` this frozen process runs from (None: a source run, or not inside a bundle)."""
    if not getattr(sys, "frozen", False):
        return None
    exe = Path(sys.executable).resolve()
    if len(exe.parents) > 3 and exe.parent.name == "MacOS" and exe.parents[1].name == "Contents" \
            and exe.parents[2].suffix == ".app":
        return exe.parents[2]
    return None


def is_translocated(path: Path) -> bool:
    return "/AppTranslocation/" in str(path) or "/AppTranslocation/" in str(path.resolve())


def install_dirs(bundle_id_is_dev: bool) -> list[Path]:
    dirs = [Path("/Applications"), Path.home() / "Applications"]
    test_dir = os.environ.get(DEV_INSTALL_ENV)
    if bundle_id_is_dev and test_dir:               # honoured for the dev id only
        dirs.append(Path(test_dir))
    return [Path(os.path.realpath(d)) for d in dirs]


def in_install_location(path: Path, dev: bool) -> bool:
    """True if the app sits directly in /Applications or ~/Applications (dev: or the test install folder)."""
    real = Path(os.path.realpath(path))
    return not is_translocated(path) and real.parent in install_dirs(dev)
