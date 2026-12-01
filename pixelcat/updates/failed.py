"""Versions that were installed and then rolled back: automatic checks skip them, "Check for updates" warns.

``data_dir()/updates/failed.json``: ``{"versions": ["1.4.0"]}``.  A damaged file counts as empty.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from .. import paths
from ..domain.updates import FeedError, Version

log = logging.getLogger(__name__)
_KEEP = 20


def _file() -> Path:
    return paths.data_dir() / "updates" / "failed.json"


def failed_versions() -> list[str]:
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
        items = data.get("versions", []) if isinstance(data, dict) else []
    except (OSError, ValueError):
        return []
    return [v for v in items if isinstance(v, str)]


def is_failed(version: str) -> bool:
    try:
        wanted = Version(version)
        return any(Version(v) == wanted for v in failed_versions() if _valid(v))
    except FeedError:
        return False


def _valid(text: str) -> bool:
    try:
        Version(text)
    except FeedError:
        return False
    return True


def remember(version: str) -> None:
    """``version`` didn't work on this Mac (rolled back)."""
    if not _valid(version) or is_failed(version):
        return
    path = _file()
    versions = [*failed_versions(), version][-_KEEP:]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"versions": versions}), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        log.warning("couldn't remember the failed version %s", version, exc_info=True)


def forget(version: str) -> None:
    try:
        gone = Version(version)
    except FeedError:
        return
    versions = [v for v in failed_versions() if not (_valid(v) and Version(v) == gone)]
    path = _file()
    try:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"versions": versions}), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        log.warning("couldn't update the failed versions", exc_info=True)
