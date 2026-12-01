"""KnownFolders, SaveMarks and InstallerPort on macOS: the user's folders under the home folder (``$HOME``, so
tests stay isolated), the protected-save marks as a JSON file next to the data folder, and the "installer": there
is nothing to run (drag the app into Applications); ``--uninstall`` is the self-update's uninstall flow."""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ...updates import buildinfo

log = logging.getLogger(__name__)

# the domain's KNOWN_FOLDERS -> their folders in the home folder (macOS doesn't redirect them)
FOLDERS = {"desktop": "Desktop", "documents": "Documents", "downloads": "Downloads", "pictures": "Pictures",
           "music": "Music", "videos": "Movies"}
NO_INSTALLER = "There's no installer on macOS: drag Pixel Cat into Applications."
RUNNING = "Pixel Cat is running: quit it first, then uninstall."


class MacKnownFolders:
    def known_folder(self, name: str) -> Path | None:
        sub = FOLDERS.get(name)
        return Path.home() / sub if sub else None


def marks_file() -> Path:
    """``~/Library/Application Support/PixelCat-marks<instance>.json`` (a dev build: ``PixelCat Dev-marks...``):
    outside the data folder, so deleting that folder keeps the marks (like the HKCU values on Windows)."""
    name = f"PixelCat{buildinfo.app_suffix()}-marks{os.environ.get('PIXELCAT_INSTANCE', '')}.json"
    return Path.home() / "Library" / "Application Support" / name   # (HOME even with APPDATA set: on purpose)


def _write_atomic(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Write ``path`` through a temp file in the same folder (never half-written); raises OSError."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class _Damaged(OSError):
    pass


class MacSaveMarks:
    """A JSON list of folder ids in :func:`marks_file` (raises OSError if it can't be read or written)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    @staticmethod
    def _load() -> set[str]:
        try:
            raw = marks_file().read_bytes()
        except FileNotFoundError:
            return set()
        try:
            ids = json.loads(raw.decode("utf-8"))
        except ValueError as e:
            raise _Damaged(f"the save marks file is damaged ({e})") from e
        if not isinstance(ids, list):
            raise _Damaged("the save marks file is damaged (not a list)")
        return {i for i in ids if isinstance(i, str)}

    @staticmethod
    def _store(ids: set[str]) -> None:
        _write_atomic(marks_file(), json.dumps(sorted(ids)).encode("utf-8"))

    def is_marked(self, folder_id: str) -> bool:
        with self._lock:
            return folder_id in self._load()

    def mark(self, folder_id: str) -> None:
        with self._lock:
            try:
                ids = self._load()
            except _Damaged:
                log.warning("the save marks file is damaged - starting it anew", exc_info=True)
                ids = set()
            if folder_id not in ids:
                self._store(ids | {folder_id})

    def forget(self, folder_id: str) -> None:
        with self._lock:
            ids = self._load()
            if folder_id in ids:
                self._store(ids - {folder_id})


class MacInstaller:
    """``--install`` says where the app goes; ``--uninstall`` (reached only from a built app) runs the uninstall
    flow without asking: it keeps the data folder and the Keychain item unless ``--delete-data`` says otherwise."""

    def __init__(self, uninstall: Callable[[bool], Any] | None = None,
                 acquire_instance: Callable[[], bool] | None = None) -> None:
        self._uninstall_app = uninstall        # (delete_data) -> UninstallResult
        self._acquire_instance = acquire_instance

    def is_setup_name(self, path: str | Path) -> bool:
        return False

    def run_quiet(self, args: Any) -> int:
        if args is None or not getattr(args, "uninstall", False) or self._uninstall_app is None:
            log.info("no installer on macOS")
            print(NO_INSTALLER)
            return 1
        return self._uninstall(bool(getattr(args, "delete_data", False)))

    def run_window(self, mode: str) -> int:
        if mode != "uninstall" or self._uninstall_app is None:
            print(NO_INSTALLER)
            return 1
        return self._uninstall(False)

    def _uninstall(self, delete_data: bool) -> int:
        assert self._uninstall_app is not None
        if self._acquire_instance is not None and not self._acquire_instance():
            print(RUNNING)
            return 1
        result = self._uninstall_app(delete_data)
        print(result.message)
        return 0 if result.ok else 1
