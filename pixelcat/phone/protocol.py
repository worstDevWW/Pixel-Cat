"""The wire format between the PC and the phone app (both sides must agree - Link.kt is the other end).

A frame: a 4-byte big-endian length, then that many bytes:
  b"J" + JSON (UTF-8)                                  - a message
  b"B" + 4-byte big-endian header length + JSON header + raw bytes   - a message with data (pictures, files)
Every message is a JSON object with its kind in "t".  The first frame on a new connection is the phone's
``pair`` (with the one-time code it scanned) or ``hello`` (its device id and token); nothing else is read
before that worked.
"""
from __future__ import annotations

import json
import struct
from typing import Any

PROTOCOL = 1
PORT = 47320                    # TLS; the same number over UDP answers "where is the PC?"; +1 serves the app (HTTP)
MAX_FRAME = 4 * 1024 * 1024
CHUNK = 256 * 1024              # files go in pieces this big
DISCOVER = "PXCAT1 DISCOVER"
HERE = "PXCAT1 HERE"


class FrameError(Exception):
    """The other side sent something that isn't a frame."""


def pack(msg: dict[str, Any], blob: bytes | None = None) -> bytes:
    body = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if blob is None:
        payload = b"J" + body
    else:
        payload = b"B" + struct.pack(">I", len(body)) + body + blob
    if len(payload) > MAX_FRAME:
        raise FrameError(f"frame too big ({len(payload)} bytes)")
    return struct.pack(">I", len(payload)) + payload


def unpack(payload: bytes) -> tuple[dict[str, Any], bytes | None]:
    """One frame's body (without its length) -> (message, data or None)."""
    if not payload:
        raise FrameError("empty frame")
    kind = payload[:1]
    try:
        if kind == b"J":
            msg, blob = json.loads(payload[1:].decode("utf-8")), None
        elif kind == b"B":
            if len(payload) < 5:
                raise FrameError("short frame")
            (n,) = struct.unpack(">I", payload[1:5])
            if 5 + n > len(payload):
                raise FrameError("bad header length")
            msg, blob = json.loads(payload[5:5 + n].decode("utf-8")), payload[5 + n:]
        else:
            raise FrameError(f"unknown frame kind {kind!r}")
    except (UnicodeDecodeError, ValueError) as exc:
        raise FrameError(f"bad JSON: {exc}") from None
    if not isinstance(msg, dict) or not isinstance(msg.get("t"), str):
        raise FrameError("a message is an object with a kind (t)")
    return msg, blob


async def read_frame(reader: Any, max_size: int = MAX_FRAME) -> tuple[dict[str, Any], bytes | None]:
    """The next frame from an asyncio StreamReader (IncompleteReadError at the end)."""
    head = await reader.readexactly(4)
    (n,) = struct.unpack(">I", head)
    if n > max_size:
        raise FrameError(f"frame too big ({n} bytes)")
    return unpack(await reader.readexactly(n))
