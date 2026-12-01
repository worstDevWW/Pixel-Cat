"""Fetch the signed feed and the disk image (blocking: call it from a worker thread).

Order of trust: ``feed.json`` and ``feed.json.sig`` are fetched, the signature over the exact feed bytes is
checked, and only then is the feed parsed.  The disk image is streamed to a file (size cap, size and sha256 from
the signed feed), and its own signature is checked last.  Anything off raises :class:`UpdateError` (a message
for the user) and leaves no file behind.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import paths
from ..domain.updates import MAX_FEED_SIZE, Asset, FeedError, Release, check_url, parse_feed
from . import buildinfo
from .signature import SignatureError, verify_bytes, verify_file

log = logging.getLogger(__name__)

DEFAULT_FEED_URL = "https://github.com/worstDevWW/Pixel-Cat/releases/latest/download/feed.json"
FEED_ENV = "PIXELCAT_UPDATE_FEED"
_TIMEOUT = (10, 30)                 # connect, read (seconds)
_SIG_MAX = 4096
_CHUNK = 256 * 1024

Get = Callable[..., Any]            # requests.get-like: get(url, stream=True, timeout=..., allow_redirects=True)


class UpdateError(Exception):
    """Checking or downloading failed; the message is for the user."""


def feed_url(configured: str = "") -> str:
    """env PIXELCAT_UPDATE_FEED, else config.json ``update_feed_url``, else the build's, else the default."""
    return (os.environ.get(FEED_ENV, "").strip() or (configured or "").strip()
            or buildinfo.feed_url() or DEFAULT_FEED_URL)


def allow_http_localhost() -> bool:
    return buildinfo.is_dev()


def updates_dir() -> Path:
    path = paths.data_dir() / "updates"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _default_get(url: str, **kwargs: Any) -> Any:
    import requests

    return requests.get(url, **kwargs)


def _read_limited(url: str, limit: int, get: Get, http_ok: bool,
                  sink: Callable[[bytes], None] | None = None, progress: Callable[[int, int], None] | None = None) -> bytes:
    """The body of ``url`` (every hop https, or http to localhost when ``http_ok``), at most ``limit`` bytes.
    With ``sink`` the bytes go there instead and the result is empty."""
    try:
        check_url(url, "the address", http_ok)
        resp = get(url, stream=True, timeout=_TIMEOUT, allow_redirects=True)
    except FeedError as e:
        raise UpdateError(f"The update address isn't allowed: {e}.") from e
    except Exception as e:  # noqa: BLE001 - requests' errors, offline ...
        raise UpdateError("Couldn't reach the update server.") from e
    try:
        for hop in [*getattr(resp, "history", []), resp]:
            try:
                check_url(getattr(hop, "url", url), "a redirect", http_ok)
            except FeedError as e:
                raise UpdateError("The update server redirected somewhere that isn't allowed.") from e
        if resp.status_code != 200:
            raise UpdateError(f"The update server answered {resp.status_code}.")
        length = resp.headers.get("Content-Length")
        if length and length.isdigit() and int(length) > limit:
            raise UpdateError("The update server sent more than expected.")
        chunks: list[bytes] = []
        total = 0
        try:
            for chunk in resp.iter_content(chunk_size=_CHUNK):
                total += len(chunk)
                if total > limit:
                    raise UpdateError("The update server sent more than expected.")
                if sink is not None:
                    sink(chunk)
                else:
                    chunks.append(chunk)
                if progress is not None:
                    progress(total, limit)
        except UpdateError:
            raise
        except Exception as e:  # noqa: BLE001
            raise UpdateError("The connection to the update server broke off.") from e
        return b"".join(chunks)
    finally:
        close = getattr(resp, "close", None)
        if close is not None:
            close()


def fetch_release(url: str, pub_b64: str | None, *, get: Get | None = None, http_ok: bool | None = None) -> Release:
    """The release the signed feed at ``url`` announces."""
    get = get or _default_get
    http_ok = allow_http_localhost() if http_ok is None else http_ok
    feed = _read_limited(url, MAX_FEED_SIZE, get, http_ok)
    sig = _read_limited(url + ".sig", _SIG_MAX, get, http_ok)
    try:
        verify_bytes(pub_b64, feed, sig)
    except SignatureError as e:
        log.warning("feed signature rejected: %s", e)
        raise UpdateError("The update information isn't signed by Pixel Cat, so it was ignored.") from e
    try:
        return parse_feed(feed, allow_http_localhost=http_ok)
    except FeedError as e:
        log.warning("feed rejected: %s", e)
        raise UpdateError("The update information is not usable.") from e


def download_asset(asset: Asset, pub_b64: str | None, *, folder: Path | None = None, get: Get | None = None,
                   http_ok: bool | None = None, progress: Callable[[int, int], None] | None = None) -> Path:
    """Download ``asset``'s disk image to a new file and verify size, sha256 and signature; returns its path."""
    get = get or _default_get
    http_ok = allow_http_localhost() if http_ok is None else http_ok
    folder = folder or updates_dir() / "download"
    folder.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="pixelcat-", suffix=".dmg", dir=folder)
    path = Path(name)
    try:
        digest = hashlib.sha256()
        size = 0
        with os.fdopen(fd, "wb") as out:
            def sink(chunk: bytes) -> None:
                nonlocal size
                digest.update(chunk)
                size += len(chunk)
                out.write(chunk)
            _read_limited(asset.url, asset.size, get, http_ok, sink, progress)
        if size != asset.size or not hmac.compare_digest(digest.hexdigest(), asset.sha256):
            raise UpdateError("The download doesn't match what the update information promised.")
        sig = _read_limited(asset.sig_url, _SIG_MAX, get, http_ok)
        try:
            verify_file(pub_b64, path, sig)
        except SignatureError as e:
            log.warning("disk image signature rejected: %s", e)
            raise UpdateError("The download isn't signed by Pixel Cat, so it was thrown away.") from e
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def clean_downloads(keep: Path | None = None) -> None:
    """Remove downloaded disk images (all but ``keep``)."""
    folder = updates_dir() / "download"
    for item in folder.glob("pixelcat-*.dmg") if folder.is_dir() else []:
        if item != keep:
            item.unlink(missing_ok=True)
