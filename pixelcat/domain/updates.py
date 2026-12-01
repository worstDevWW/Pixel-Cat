"""Self-update types: versions, the release feed and what an update step answers (standard library only).

``feed.json`` (schema 1)::

    {"schema": 1, "version": "1.4.0", "notes": "...", "published": "2026-11-01", "min_macos": "14.0",
     "assets": [{"arch": "arm64", "url": "https://...dmg", "sig_url": "https://...dmg.sig",
                 "sha256": "<64 hex>", "size": 41234567}]}
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import total_ordering
from typing import Literal
from urllib.parse import urlsplit

FEED_SCHEMA = 1
MAX_ASSET_SIZE = 300 * 1024 * 1024      # a disk image bigger than this is refused (the app is ~100 MB)
MAX_FEED_SIZE = 256 * 1024
_LOCAL_HOSTS = ("localhost", "127.0.0.1")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_VERSION = re.compile(r"v?([0-9]{1,9})(\.[0-9]{1,9}){0,5}")


class FeedError(ValueError):
    """The feed (or a version in it) is not usable; the message says why."""


@total_ordering
class Version:
    """A dotted numeric version ("1.4", "1.4.0.2"); ``1.4 == 1.4.0``."""

    __slots__ = ("text", "parts")

    def __init__(self, text: str) -> None:
        match = _VERSION.fullmatch(text.strip()) if isinstance(text, str) else None
        if match is None:
            raise FeedError(f"not a version: {text!r}")
        self.text = text.strip().removeprefix("v")
        self.parts = tuple(int(p) for p in self.text.split("."))

    def _key(self) -> tuple[int, ...]:
        parts = list(self.parts)
        while len(parts) > 1 and parts[-1] == 0:
            parts.pop()
        return tuple(parts)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Version) and self._key() == other._key()

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        return self._key() < other._key()

    def __hash__(self) -> int:
        return hash(self._key())

    def __str__(self) -> str:
        return self.text

    def __repr__(self) -> str:
        return f"Version({self.text!r})"


@dataclass(frozen=True)
class Asset:
    arch: str            # "arm64" / "x86_64"
    url: str             # the disk image
    sig_url: str         # its Ed25519 signature (raw 64 bytes, or base64)
    sha256: str          # of the disk image (lower-case hex)
    size: int            # bytes


@dataclass(frozen=True)
class Release:
    version: str                         # as published, "1.4.0"
    notes: str = ""
    published: str = ""
    min_macos: str = "0"
    assets: tuple[Asset, ...] = field(default_factory=tuple)

    @property
    def parsed(self) -> Version:
        return Version(self.version)

    def asset_for(self, arch: str) -> Asset | None:
        return next((a for a in self.assets if a.arch == arch), None)

    def newer_than(self, current: str) -> bool:
        try:
            return self.parsed > Version(current)
        except FeedError:
            return False


@dataclass(frozen=True)
class StartResult:
    """What ``prepare_start`` decided: carry on starting, or exit (the app was relaunched or quit on purpose)."""

    action: Literal["continue", "exit"] = "continue"
    message: str = ""                    # shown to the user once the UI is up


@dataclass(frozen=True)
class InstallResult:
    status: Literal["relaunched", "rolled_back", "failed", "cancelled"]
    message: str = ""


@dataclass(frozen=True)
class UninstallResult:
    ok: bool
    message: str = ""
    nothing_done: bool = False   # it failed before any step that can't be undone: the app may carry on as it was


def check_url(value: object, what: str, allow_http_localhost: bool) -> str:
    if not isinstance(value, str) or not value or len(value) > 2048:
        raise FeedError(f"{what} is missing")
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
    except ValueError as e:
        raise FeedError(f"{what} is not a URL") from e
    if parts.username is not None or parts.password is not None or not host:
        raise FeedError(f"{what} is not a plain URL")
    if parts.scheme == "https":
        return value
    if parts.scheme == "http" and allow_http_localhost and host in _LOCAL_HOSTS:
        return value
    raise FeedError(f"{what} must be https")


def _asset(raw: object, allow_http_localhost: bool) -> Asset:
    if not isinstance(raw, dict):
        raise FeedError("an asset is not an object")
    arch, sha, size = raw.get("arch"), raw.get("sha256"), raw.get("size")
    if not isinstance(arch, str) or not re.fullmatch(r"[a-z0-9_]{1,16}", arch):
        raise FeedError("an asset has no arch")
    if not isinstance(sha, str) or not _SHA256.fullmatch(sha.lower()):
        raise FeedError("an asset has no valid sha256")
    if isinstance(size, bool) or not isinstance(size, int) or not 0 < size <= MAX_ASSET_SIZE:
        raise FeedError(f"an asset's size is missing or over {MAX_ASSET_SIZE // 2**20} MB")
    return Asset(arch, check_url(raw.get("url"), "an asset's url", allow_http_localhost),
                 check_url(raw.get("sig_url"), "an asset's sig_url", allow_http_localhost), sha.lower(), size)


def parse_feed(data: bytes, *, allow_http_localhost: bool = False) -> Release:
    """The release in ``feed.json`` bytes.  Raises FeedError for anything off (call it only after the signature)."""
    if len(data) > MAX_FEED_SIZE:
        raise FeedError("the feed is far too big")
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise FeedError("the feed is not JSON") from e
    if not isinstance(doc, dict):
        raise FeedError("the feed is not an object")
    if doc.get("schema") != FEED_SCHEMA or isinstance(doc.get("schema"), bool):
        raise FeedError(f"unknown feed schema {doc.get('schema')!r}")
    version = Version(doc.get("version") if isinstance(doc.get("version"), str) else "")
    min_macos = doc.get("min_macos", "0")
    Version(min_macos if isinstance(min_macos, str) else "")
    notes, published = doc.get("notes", ""), doc.get("published", "")
    if not isinstance(notes, str) or not isinstance(published, str):
        raise FeedError("notes and published must be text")
    raw_assets = doc.get("assets")
    if not isinstance(raw_assets, list) or not raw_assets:
        raise FeedError("the feed has no assets")
    assets = tuple(_asset(a, allow_http_localhost) for a in raw_assets)
    if len({a.arch for a in assets}) != len(assets):
        raise FeedError("two assets for one arch")
    return Release(version.text, notes[:20000], published[:64], min_macos, assets)
