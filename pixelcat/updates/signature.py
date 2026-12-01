"""Ed25519 signature check (PyCA ``cryptography``, imported only when a signature is checked).

Both functions return None when the signature is good and raise :class:`SignatureError` otherwise, so a caller
can't carry on by forgetting to look at a result.  A signature is the raw 64 bytes or their base64 text.
"""
from __future__ import annotations

import base64
import binascii
from pathlib import Path

from ..domain.updates import MAX_ASSET_SIZE

_SIG_LEN = 64


class SignatureError(Exception):
    """The signature is missing, malformed or wrong, or the key is unusable."""


def decode_signature(sig: bytes) -> bytes:
    if len(sig) == _SIG_LEN:
        return sig
    try:
        raw = base64.b64decode(sig.strip(), validate=True)
    except (binascii.Error, ValueError) as e:
        raise SignatureError("the signature is malformed") from e
    if len(raw) != _SIG_LEN:
        raise SignatureError("the signature is malformed")
    return raw


def _public_key(pub_b64: str | None):  # type: ignore[no-untyped-def]
    if not pub_b64:
        raise SignatureError("there is no public key: updates are off")
    try:
        raw = base64.b64decode(pub_b64, validate=True)
    except (binascii.Error, ValueError) as e:
        raise SignatureError("the public key is malformed") from e
    if len(raw) != 32:
        raise SignatureError("the public key is malformed")
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        return Ed25519PublicKey.from_public_bytes(raw)
    except ValueError as e:
        raise SignatureError("the public key is malformed") from e


def verify_bytes(pub_b64: str | None, data: bytes, sig: bytes) -> None:
    key = _public_key(pub_b64)
    raw = decode_signature(sig)
    from cryptography.exceptions import InvalidSignature

    try:
        key.verify(raw, data)
    except InvalidSignature as e:
        raise SignatureError("the signature doesn't match") from e


def verify_file(pub_b64: str | None, path: Path, sig: bytes) -> None:
    try:
        if path.stat().st_size > MAX_ASSET_SIZE:
            raise SignatureError("the file is too big")
        data = path.read_bytes()
    except OSError as e:
        raise SignatureError(f"the file can't be read ({e.strerror or e})") from e
    verify_bytes(pub_b64, data, sig)
