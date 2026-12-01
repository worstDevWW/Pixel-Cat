"""Test helpers for the self-update: signing with the throwaway test key, a fake network, a fake port."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pixelcat.domain.updates import InstallResult, Release, StartResult, UninstallResult

KEY_FILE = Path(__file__).resolve().parents[1] / "fixtures" / "TEST-ONLY-update-signing-key.pem"
FEED_URL = "https://updates.example/feed.json"
DMG_URL = "https://updates.example/Pixel-Cat-2.0.dmg"


def throwaway_key() -> Ed25519PrivateKey:
    key = serialization.load_pem_private_key(KEY_FILE.read_bytes(), password=None)
    assert isinstance(key, Ed25519PrivateKey)
    return key


def other_key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def pub_b64(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode()


def sign(data: bytes, key: Ed25519PrivateKey | None = None) -> bytes:
    return (key or throwaway_key()).sign(data)


def feed_doc(dmg: bytes, version: str = "2.0", **over: Any) -> dict[str, Any]:
    doc = {"schema": 1, "version": version, "notes": "Better cat", "published": "2026-11-01", "min_macos": "14.0",
           "assets": [{"arch": "arm64", "url": DMG_URL, "sig_url": DMG_URL + ".sig",
                       "sha256": hashlib.sha256(dmg).hexdigest(), "size": len(dmg)}]}
    doc.update(over)
    return doc


class FakeResponse:
    def __init__(self, url: str, body: bytes, status: int = 200, history: list[Any] | None = None) -> None:
        self.url, self.status_code, self.history, self._body = url, status, history or [], body
        self.headers = {"Content-Length": str(len(body))}
        self.closed = False

    def iter_content(self, chunk_size: int = 1):  # type: ignore[no-untyped-def]
        for i in range(0, len(self._body), 1000):
            yield self._body[i:i + 1000]

    def close(self) -> None:
        self.closed = True


class FakeNet:
    """``get`` for feed.py: ``serve(url, bytes)``; unknown URLs fail like an offline Mac."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.requested: list[str] = []

    def serve(self, url: str, body: bytes) -> None:
        self.files[url] = body

    def publish(self, dmg: bytes, version: str = "2.0", key: Ed25519PrivateKey | None = None,
                feed_url: str = FEED_URL, **over: Any) -> bytes:
        feed = json.dumps(feed_doc(dmg, version, **over)).encode()
        self.serve(feed_url, feed)
        self.serve(feed_url + ".sig", sign(feed, key))
        self.serve(DMG_URL, dmg)
        self.serve(DMG_URL + ".sig", sign(dmg, key))
        return feed

    def __call__(self, url: str, **_kwargs: Any) -> FakeResponse:
        self.requested.append(url)
        if url not in self.files:
            raise ConnectionError("offline")
        return FakeResponse(url, self.files[url])


class FakeSelfUpdate:
    """A SelfUpdatePort that records what the core asks and answers what the test says."""

    def __init__(self, *, supported: bool = True, blocked: str | None = None, version: str = "1.0") -> None:
        self._supported, self.blocked, self.version = supported, blocked, version
        self.start_result = StartResult("continue")
        self.install_result = InstallResult("relaunched")
        self.uninstall_result = UninstallResult(True)
        self.calls: list[tuple[str, Any]] = []
        self.during_install: Any = None          # called inside install() (a worker thread)
        self.installed_dmg_bytes: bytes | None = None

    def supported(self) -> bool:
        return self._supported

    def blocked_reason(self) -> str | None:
        return self.blocked

    def current_version(self) -> str:
        return self.version

    def arch(self) -> str:
        return "arm64"

    def prepare_start(self, ui):  # type: ignore[no-untyped-def]
        self.calls.append(("prepare_start", ui))
        return self.start_result

    def started(self) -> None:
        self.calls.append(("started", None))

    def user_wait(self, waiting: bool) -> None:
        self.calls.append(("user_wait", waiting))

    def install(self, release: Release, dmg: Path, ui) -> InstallResult:  # type: ignore[no-untyped-def]
        self.calls.append(("install", release.version))
        self.installed_dmg_bytes = dmg.read_bytes()
        ui.progress("working")
        if self.during_install is not None:
            self.during_install()
        return self.install_result

    def uninstall(self, keep_progress_to: Path | None) -> UninstallResult:
        self.calls.append(("uninstall", keep_progress_to))
        return self.uninstall_result
