"""The authenticated hand-over of the data key from the running version to the one it just installed.

Why: a Keychain item is bound to the build that last wrote it (its partition list names that build's cdhash), so
a new version would get a login-password prompt on its first read.  The running version still owns the item: it
serves the key on a Unix socket to the new version only, which re-writes the item (``SecItemUpdate``) and so
becomes the owner.  Only the data key travels (the signing keychain's password is sealed with it on disk).

* The socket lives in a fresh 0700 folder under the per-user temporary folder (``confstr(_CS_DARWIN_USER_TEMP_DIR)``) (short: a socket path must stay under
  104 bytes); its path goes in the pending file.  The client checks the folder's owner and mode before it connects.
* Both sides identify the peer by the audit token of the connection (``LOCAL_PEERTOKEN``) -> its live code
  (``SecCodeCopyGuestWithAttributes``) -> it must satisfy the shared designated requirement (strict) and run from
  inside the expected folder.
* The server refuses to start unless the new bundle declares exactly our DR (an ad-hoc DR names one build: never
  shared) and passes the strict static validity check.
The key is never logged.

Order on the wire (each side verifies the other while the other is still connected and waiting; a peer that has
already closed can't be identified): the client connects, verifies the server and sends a 1-byte hello; the server
verifies the client, waits for the hello, sends the answer, shuts its write side and waits for the client to close.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import socket
import stat
import tempfile
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from . import codesig

log = logging.getLogger(__name__)

SOL_LOCAL = 0
LOCAL_PEERTOKEN = 6
CS_DARWIN_USER_TEMP_DIR = 65537     # _CS_DARWIN_USER_TEMP_DIR (<unistd.h>): Python's confstr_names lacks the name
MAX_SOCKET_PATH = 104               # sockaddr_un.sun_path on macOS, with its NUL
PROTOCOL = 1
HELLO = b"\x01"
SOCKET_NAME = "h"


class HandoffError(RuntimeError):
    """The hand-over can't happen (the message says why); never fatal for the update."""


class KeyStore(Protocol):
    def export_key(self) -> bytes | None: ...
    def adopt_key(self, key: bytes) -> None: ...


def new_socket_dir() -> Path:
    """A fresh private folder for the socket (``mkdtemp`` makes it 0700)."""
    base = os.confstr(CS_DARWIN_USER_TEMP_DIR) or ""
    if not base:
        raise HandoffError("no per-user temporary folder")
    folder = Path(tempfile.mkdtemp(prefix="pc", dir=base))
    if len(os.fsencode(str(folder / SOCKET_NAME))) >= MAX_SOCKET_PATH:
        folder.rmdir()
        raise HandoffError("the socket path would be too long")
    return folder


def check_socket_dir(folder: Path) -> None:
    """The folder must be a real directory of ours that nobody else can enter or change."""
    try:
        st = os.lstat(folder)
    except OSError as exc:
        raise HandoffError(f"the handoff folder is gone: {exc}") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise HandoffError("the handoff folder isn't a folder")
    if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) & 0o077:
        raise HandoffError("the handoff folder isn't private to this user")


def _inside(path: Path | None, roots: Sequence[Path]) -> bool:
    if path is None:
        return False
    real = Path(os.path.realpath(path))
    return any(real.is_relative_to(Path(os.path.realpath(root))) for root in roots)


def verify_peer(conn: socket.socket, requirement: str, roots: Sequence[Path],
                code: codesig.CodeSigning) -> codesig.Peer:
    """Who is on the other end of ``conn``: satisfies ``requirement`` and runs from inside one of ``roots``."""
    try:
        token = conn.getsockopt(SOL_LOCAL, LOCAL_PEERTOKEN, 32)
    except OSError as exc:
        return codesig.Peer(False, None, f"the peer's audit token is unavailable ({exc})")
    peer = code.check_peer(token, requirement)
    if peer.ok and not _inside(peer.path, roots):
        return codesig.Peer(False, peer.path, "the peer runs from an unexpected place")
    return peer


class Server:
    """Serves the key to the first peer that verifies, for as long as it runs (until :meth:`stop`)."""

    def __init__(self, folder: Path, key: bytes, requirement: str, roots: Sequence[Path],
                 code: codesig.CodeSigning) -> None:
        self.folder = folder
        self.path = folder / SOCKET_NAME
        self._key, self._requirement, self._roots, self._code = key, requirement, tuple(roots), code
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self.served = 0

    def start(self) -> None:
        check_socket_dir(self.folder)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(self.path))
            os.chmod(self.path, 0o600)
            sock.listen(4)
        except OSError:
            sock.close()
            raise
        sock.settimeout(0.25)
        self._sock = sock
        self._thread = threading.Thread(target=self._loop, name="key-handoff", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                try:
                    peer = verify_peer(conn, self._requirement, self._roots, self._code)
                    if not peer.ok:
                        log.warning("key handoff refused: %s", peer.reason)
                        continue
                    if conn.recv(1) != HELLO:
                        log.warning("key handoff refused: no hello")
                        continue
                    msg = {"v": PROTOCOL, "key": base64.b64encode(self._key).decode("ascii")}
                    conn.sendall(json.dumps(msg).encode("ascii"))
                    self.served += 1
                    log.info("the data key was handed to the new version")
                    conn.shutdown(socket.SHUT_WR)
                    while conn.recv(64):         # until the client has it and closes (or the timeout)
                        pass
                except Exception:  # noqa: BLE001 - one bad connection never ends the server
                    log.warning("key handoff failed", exc_info=True)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(2)
        if self._sock is not None:
            self._sock.close()
        try:
            self.path.unlink(missing_ok=True)
            self.folder.rmdir()
        except OSError:
            pass


def start_server(install: Path, store: KeyStore, code: codesig.CodeSigning) -> tuple[Server | None, str]:
    """Serve our data key to the new bundle at ``install`` (its folder is returned in ``server.folder``).
    (None, why) if the hand-over must not happen: the update goes on and the new version asks for the password."""
    own = code.own_requirement()
    if codesig.is_adhoc(own):
        return None, "our own signature is ad-hoc: nothing to share"
    assert own is not None
    if code.bundle_requirement(install) != own:
        return None, "the new bundle declares another designated requirement"
    check = code.check_bundle(install, own)
    if not check.ok:
        return None, f"the new bundle fails the integrity check: {check.reason}"
    key = store.export_key()
    if key is None:
        return None, "there is no data key to hand over"
    try:
        folder = new_socket_dir()
        server = Server(folder, key, own, [install], code)
        server.start()
    except (HandoffError, OSError) as exc:
        return None, f"the handoff socket can't be made: {exc}"
    return server, ""


def receive(socket_path: Path, requirement: str, roots: Sequence[Path], code: codesig.CodeSigning,
            timeout: float = 5.0) -> bytes:
    """Fetch the key from the running (old) version.  Raises HandoffError."""
    check_socket_dir(socket_path.parent)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout)
        try:
            conn.connect(str(socket_path))
        except OSError as exc:
            raise HandoffError(f"can't connect to the old version: {exc}") from exc
        peer = verify_peer(conn, requirement, roots, code)
        if not peer.ok:
            raise HandoffError(f"the old version isn't who it should be: {peer.reason}")
        data = b""
        try:
            conn.sendall(HELLO)
            while len(data) < 4096:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
        except OSError as exc:
            raise HandoffError(f"the old version didn't answer: {exc}") from exc
    if not data:
        raise HandoffError("the old version refused us")
    try:
        msg = json.loads(data)
        key = base64.b64decode(msg["key"], validate=True)
    except (ValueError, KeyError, TypeError) as exc:
        raise HandoffError("the old version sent something unreadable") from exc
    if msg.get("v") != PROTOCOL or len(key) != 32:
        raise HandoffError("the old version sent an unknown message")
    return key


def adopt(socket_path: Path, store: KeyStore, code: codesig.CodeSigning, roots: Sequence[Path]) -> str | None:
    """New version: receive the key and re-write the Keychain item.  None on success, else why not."""
    own = code.own_requirement()
    if codesig.is_adhoc(own):
        return "our own signature is ad-hoc"
    assert own is not None
    try:
        key = receive(socket_path, own, roots, code)
        store.adopt_key(key)
    except HandoffError as exc:
        return str(exc)
    except OSError as exc:      # (SecretStoreUnavailable)
        return f"the Keychain refused the key: {exc}"
    return None
