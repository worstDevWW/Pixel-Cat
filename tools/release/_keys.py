"""Shared helpers of the release tools: key loading and the .sig file format.

A .sig file holds the base64 of the raw 64-byte Ed25519 signature of the file's exact bytes
(one line, trailing newline), the same format pixelcat/updates/signature.py verifies.
"""
from __future__ import annotations

import base64
import binascii
import os
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

KEY_ENV = "PIXELCAT_RELEASE_SIGNING_KEY"


def load_private_key(pem: str) -> Ed25519PrivateKey:
    """Parse a PEM private key; text before the BEGIN line (a comment) is ignored."""
    start = pem.find("-----BEGIN")
    if start < 0:
        raise ValueError("no PEM block found in the signing key")
    key = serialization.load_pem_private_key(pem[start:].encode(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("the signing key is not an Ed25519 key")
    return key


def key_from_env_or_file(key_file: str | None) -> Ed25519PrivateKey:
    if key_file:
        return load_private_key(Path(key_file).expanduser().read_text())
    pem = os.environ.get(KEY_ENV, "")
    if not pem.strip():
        raise ValueError(f"no signing key: set {KEY_ENV} (PEM) or pass --key FILE")
    return load_private_key(pem)


def public_key_from_b64(text: str) -> Ed25519PublicKey:
    raw = base64.b64decode(text.strip(), validate=True)
    if len(raw) != 32:
        raise ValueError("a public key is 32 raw bytes (base64)")
    return Ed25519PublicKey.from_public_bytes(raw)


def public_b64(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode()


def sign_bytes(key: Ed25519PrivateKey, data: bytes) -> str:
    return base64.b64encode(key.sign(data)).decode() + "\n"


def verify_bytes(public: Ed25519PublicKey, data: bytes, sig_text: str) -> bool:
    try:
        sig = base64.b64decode(sig_text.strip(), validate=True)
    except (binascii.Error, ValueError):
        return False
    if len(sig) != 64:
        return False
    try:
        public.verify(sig, data)
    except InvalidSignature:
        return False
    return True
