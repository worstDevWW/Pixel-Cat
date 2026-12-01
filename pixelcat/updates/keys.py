"""The public keys that sign releases (base64 of the raw 32-byte Ed25519 key).

Release builds trust ``RELEASE_PUBLIC_KEY`` only; dev builds trust ``TEST_PUBLIC_KEY`` only (so a leaked test
key can never sign a release and a release key never has to touch a test).
"""
from __future__ import annotations

# MAINTAINER: run  python tools/release/make_keys.py  once, keep the private key in the repo secret the release
# workflow reads, and paste the printed public key here.  While this is None, release builds don't update.
RELEASE_PUBLIC_KEY: str | None = None

# Throwaway: its private half is tests/fixtures/TEST-ONLY-update-signing-key.pem, committed on purpose.
TEST_PUBLIC_KEY: str | None = "5d9qna/xaOrZ06SVRB56eOVl3I2VkkFyArx3lRnQQBs="


def key_for_channel(channel: str | None) -> str | None:
    """The one key this build trusts; None = no key, so the updater stays off."""
    if channel == "release":
        return RELEASE_PUBLIC_KEY
    if channel == "dev":
        return TEST_PUBLIC_KEY
    return None
