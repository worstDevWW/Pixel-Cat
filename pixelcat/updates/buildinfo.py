"""What kind of build this is: ``build_info.json`` next to the code inside a bundle (written by build_mac.py).

``{"channel": "release" | "dev", "bundle_id": "...", "feed_url": "...", "test_crash_before_ui": true}`` (the last
two are optional; the last is honoured on the dev channel only).  A source run (or a build without the
file) has channel None and behaves as it always did.  The dev channel keeps its data apart: ``PixelCat Dev``.
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

CHANNELS = ("release", "dev")
_cache: dict[str, Any] | None = None


def _read() -> dict[str, Any]:
    bundle = getattr(sys, "_MEIPASS", None)
    if not getattr(sys, "frozen", False) or not bundle:
        return {}
    try:
        data = json.loads((Path(bundle) / "build_info.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    if data.get("channel") not in CHANNELS:
        log.warning("build_info.json has an unknown channel %r - ignored", data.get("channel"))
        return {}
    return data


def info() -> dict[str, Any]:
    global _cache
    if _cache is None:
        _cache = _read()
    return _cache


def channel() -> str | None:
    value = info().get("channel")
    return value if value in CHANNELS else None


def is_dev() -> bool:
    return channel() == "dev"


def app_suffix() -> str:
    """"" for release and source runs, " Dev" for a dev build (data folder ``PixelCat Dev``)."""
    return " Dev" if is_dev() else ""


def bundle_id() -> str | None:
    value = info().get("bundle_id")
    return value if isinstance(value, str) and value else None


def feed_url() -> str | None:
    value = info().get("feed_url")
    return value if isinstance(value, str) and value else None


def test_crash_before_ui() -> bool:
    """Dev builds only (the rollback test): the app quits with code 3 after loading its data, before the UI."""
    return is_dev() and info().get("test_crash_before_ui") is True
