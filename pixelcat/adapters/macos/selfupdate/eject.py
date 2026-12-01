"""Eject the disk image the app was installed from, so non-technical users don't have to.

While it is mounted LaunchServices knows a second copy with our bundle id and System Settings may store the
Accessibility grant for that copy.  Only an image that holds a copy of *this* app is touched, and never by force.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from . import bundle
from .layout import Context

log = logging.getLogger(__name__)

VOLUMES = Path("/Volumes")


def _inside(path: Path, folder: Path) -> bool:
    real, base = Path(os.path.realpath(path)), Path(os.path.realpath(folder))
    return real == base or base in real.parents


def _our_apps(mount: Path, bundle_id: str) -> list[Path]:
    apps = []
    try:
        candidates = sorted(p for p in mount.glob("*.app") if p.is_dir() and not p.is_symlink())
    except OSError:
        return []
    for app in candidates:
        try:
            if bundle.read_info(app).bundle_id == bundle_id:
                apps.append(app)
        except bundle.BundleError:
            continue
    return apps


def eject_install_images(ctx: Context) -> None:
    """Detach every mounted disk image that holds our app and forget its stale LaunchServices records.  Never raises."""
    try:
        _eject(ctx)
    except Exception:  # noqa: BLE001 - never reaches the user
        log.warning("ejecting the install disk image failed", exc_info=True)


def _eject(ctx: Context) -> None:
    for mount in bundle.attached_mounts():
        if _inside(mount, ctx.layout.updates) or (ctx.bundle is not None and _inside(ctx.bundle, mount)):
            continue
        apps = _our_apps(mount, ctx.bundle_id)
        if not apps:
            continue
        for app in apps:
            bundle.unregister(app)
        try:
            bundle.detach_idle(mount)
        except bundle.BundleError as exc:
            log.info("left the disk image %s mounted: %s", mount, exc)
        else:
            log.info("ejected the disk image %s", mount)
    for path in bundle.registered_paths(ctx.bundle_id):
        if VOLUMES in path.parents and not path.exists():
            bundle.unregister(path)
            log.info("forgot the stale LaunchServices record %s", path)
