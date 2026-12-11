"""The phone link's network side: an asyncio loop in its own thread.

- TLS (this PC's certificate - pairing.Identity) on ``port``: the phone's first frame is ``pair`` (the
  one-time code - the app decides, see PhoneLink) or ``hello`` (device id + token, checked here).  Then
  frames both ways; the phone pings every 20 s, a silent connection is closed after 70 s.
- UDP on the same port: "PXCAT1 DISCOVER <pc id>" gets "PXCAT1 HERE <pc id> <port>" - the phone finds
  the PC again when its address changed.  Only this PC's id is answered.
- HTTP (``serve_apk``): the phone app's APK at a random path, only after the user asked for it in the "Connect a
  phone" window (plain HTTP on the local network - the window says so), only to private addresses, only while
  that window is open.
Everything the phone says goes to ``on_event(kind, sid, msg, blob)`` (called on this thread - the
owner moves it to the GUI thread).
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import secrets
import ssl
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

from . import protocol

log = logging.getLogger(__name__)

HELLO_TIMEOUT_S = 15
HELLO_MAX = 16 * 1024                  # the first frame (pair / hello) is small - nothing big before signing in
PAIR_WAIT_S = 150                      # the user's ALLOW (the phone waits as long)
IDLE_S = 70
MAX_BUFFER = 24 * 1024 * 1024          # a phone this far behind is disconnected
DROP_ABOVE = 768 * 1024                # droppable frames (live pictures) wait for a buffer below this
FAILS_PER_MIN = 8
MAX_UNSIGNED = 16                      # connections that haven't signed in yet, in all ...
MAX_UNSIGNED_PER_PEER = 4              # ... and from one address


class _Session:
    def __init__(self, sid: str, writer: asyncio.StreamWriter, peer: str) -> None:
        self.sid = sid
        self.writer = writer
        self.peer = peer
        self.phone: str | None = None
        self.last = time.monotonic()
        self.decision: asyncio.Future | None = None


class PhoneServer:
    def __init__(self, ssl_ctx: ssl.SSLContext, pc_id: str, check: Callable[[Any, Any], Any],
                 on_event: Callable[[str, str, Any, Any], None]) -> None:
        self.ssl_ctx = ssl_ctx
        self.pc_id = pc_id
        self.check = check
        self.on_event = on_event
        self.port = 0
        self.bind = ""
        self.loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._sessions: dict[str, _Session] = {}
        self._servers: list[Any] = []
        self._udp: Any = None
        self._http: Any = None
        self.apk_port = 0
        self._apk: tuple[str, Path] | None = None
        self._fails: dict[str, deque] = {}
        self._ready = threading.Event()
        self.error = ""

    # ------------------------------------------------------------------ start / stop (GUI thread)
    def start(self, bind: str, port: int, tries: int = 10) -> int:
        """Listen on ``bind`` (the first free port from ``port``); returns the port (0: it couldn't)."""
        self.bind = bind
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, args=(bind, port, tries), name="phone-link", daemon=True)
        self._thread.start()
        self._ready.wait(10)
        return self.port

    def stop(self) -> None:
        loop = self.loop
        if loop is None:
            return
        fut = asyncio.run_coroutine_threadsafe(self._shutdown(), loop)
        try:
            fut.result(5)
        except Exception:  # noqa: BLE001
            log.debug("phone link: shutdown", exc_info=True)
        loop.call_soon_threadsafe(loop.stop)
        if self._thread is not None:
            self._thread.join(5)
        self.loop = None
        self.port = 0

    @property
    def running(self) -> bool:
        return self.loop is not None and self.port > 0

    # ------------------------------------------------------------------ talking to phones (any thread)
    def send(self, sid: str, msg: dict[str, Any], blob: bytes | None = None, droppable: bool = False) -> None:
        loop = self.loop
        if loop is None:
            return
        try:
            data = protocol.pack(msg, blob)
        except protocol.FrameError:
            log.warning("phone link: %s too big to send", msg.get("t"))
            return
        loop.call_soon_threadsafe(self._write, sid, data, droppable)

    def send_file(self, sid: str, req: Any, path: Path, name: str) -> None:
        """A file to the phone in pieces (read here, as fast as the phone takes it)."""
        if self.loop is not None:
            asyncio.run_coroutine_threadsafe(self._send_file(sid, req, path, name), self.loop)

    def close(self, sid: str) -> None:
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self._close, sid)

    def decide(self, sid: str, ok: bool, reply: dict[str, Any]) -> None:
        """The app's answer to a ``pair`` (the reply goes to the phone, then the connection is closed)."""
        loop = self.loop
        if loop is None:
            return

        def done() -> None:
            s = self._sessions.get(sid)
            if s is not None and s.decision is not None and not s.decision.done():
                s.decision.set_result((ok, reply))

        loop.call_soon_threadsafe(done)

    def serve_apk(self, path: Path | None) -> str | None:
        """Offer the phone app (None: stop).  Returns the URL path ("/<token>/PixelCat.apk")."""
        loop = self.loop
        if loop is None:
            return None
        if path is None:
            self._apk = None
            return None
        token = secrets.token_urlsafe(9)
        self._apk = (token, path)
        if self._http is None:
            fut = asyncio.run_coroutine_threadsafe(self._start_http(), loop)
            try:
                fut.result(5)
            except Exception:  # noqa: BLE001
                log.warning("phone link: no download server", exc_info=True)
                return None
        return f"/{token}/PixelCat.apk"

    # ------------------------------------------------------------------ the loop
    def _run(self, bind: str, port: int, tries: int) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop
        try:
            loop.run_until_complete(self._listen(bind, port, tries))
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc) or type(exc).__name__
            log.warning("phone link: can't listen: %s", self.error)
            self.port = 0
        self._ready.set()
        if self.port:
            loop.create_task(self._reaper())
            try:
                loop.run_forever()
            finally:
                try:
                    pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                    for t in pending:
                        t.cancel()
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    loop.run_until_complete(loop.shutdown_asyncgens())
                except Exception:  # noqa: BLE001
                    pass
        loop.close()
        self.loop = None

    async def _listen(self, bind: str, port: int, tries: int) -> None:
        """The first port from ``port`` that's free for TCP (the link) and UDP (finding the PC) - or, if no port has
        both, the first free for TCP (then the phone can't find the PC when its address changes)."""
        last: Exception | None = None
        fallback: int | None = None
        loop = asyncio.get_running_loop()
        for p in range(port, port + max(1, tries)):
            try:
                srv = await asyncio.start_server(self._client, bind, p, ssl=self.ssl_ctx,
                                                 ssl_handshake_timeout=HELLO_TIMEOUT_S)
            except OSError as exc:
                last = exc
                continue
            try:
                self._udp, _proto = await loop.create_datagram_endpoint(
                    lambda: _Discovery(self), local_addr=(bind, p), allow_broadcast=True)
            except OSError:
                fallback = p if fallback is None else fallback
                srv.close()
                await srv.wait_closed()
                continue
            self._servers.append(srv)
            self.port = p
            log.info("phone link: listening on %s:%d", bind, p)
            return
        if fallback is not None:
            srv = await asyncio.start_server(self._client, bind, fallback, ssl=self.ssl_ctx,
                                             ssl_handshake_timeout=HELLO_TIMEOUT_S)
            self._servers.append(srv)
            self.port = fallback
            log.info("phone link: listening on %s:%d (no discovery: its UDP port is taken)", bind, fallback)
            return
        raise last or OSError("no free port")

    async def _shutdown(self) -> None:
        for s in list(self._sessions.values()):
            self._close(s.sid)
        for srv in self._servers:
            srv.close()
        if self._udp is not None:
            self._udp.close()
        if self._http is not None:
            self._http.close()
        self._servers, self._udp, self._http = [], None, None

    async def _reaper(self) -> None:
        while True:
            await asyncio.sleep(10)
            now = time.monotonic()
            for s in list(self._sessions.values()):
                if s.decision is not None and not s.decision.done():
                    continue                          # (waiting for the user's ALLOW - its own timeout)
                if now - s.last > IDLE_S:
                    log.info("phone link: %s went quiet", s.peer)
                    self._close(s.sid)

    def _failed(self, peer: str) -> bool:
        """Too many failed sign-ins from there in the last minute?"""
        q = self._fails.setdefault(peer, deque())
        now = time.monotonic()
        while q and now - q[0] > 60:
            q.popleft()
        return len(q) >= FAILS_PER_MIN

    def _fail(self, peer: str) -> None:
        self._fails.setdefault(peer, deque()).append(time.monotonic())

    def _too_many(self, peer: str) -> bool:
        """Connections that haven't signed in yet: a few per address, a few more in all."""
        waiting = [s for s in self._sessions.values() if s.phone is None]
        return len(waiting) > MAX_UNSIGNED or sum(1 for s in waiting if s.peer == peer) > MAX_UNSIGNED_PER_PEER

    async def _await_decision(self, s: _Session, reader: asyncio.StreamReader) -> tuple[bool, dict[str, Any]] | None:
        """The user's answer to a pairing - None if the phone went away first (or nobody answered in time)."""
        assert s.decision is not None
        gone = asyncio.ensure_future(reader.read(1))   # (the phone sends nothing more while it waits: data = gone)
        try:
            done, _p = await asyncio.wait({s.decision, gone}, timeout=PAIR_WAIT_S,
                                          return_when=asyncio.FIRST_COMPLETED)
        finally:
            gone.cancel()
        if s.decision in done:
            return s.decision.result()
        if not s.decision.done():
            s.decision.cancel()
        return None

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = str((writer.get_extra_info("peername") or ("?",))[0])
        sid = secrets.token_hex(6)
        s = _Session(sid, writer, peer)
        self._sessions[sid] = s
        opened = paired = False
        try:
            if self._failed(peer) or self._too_many(peer):
                return
            try:
                msg, _blob = await asyncio.wait_for(protocol.read_frame(reader, HELLO_MAX), HELLO_TIMEOUT_S)
            except (asyncio.TimeoutError, protocol.FrameError, asyncio.IncompleteReadError):
                self._fail(peer)
                return
            kind = msg.get("t")
            if kind == "pair":
                s.decision = asyncio.get_running_loop().create_future()
                paired = True
                self.on_event("pair", sid, {"code": msg.get("code"), "name": msg.get("name"), "peer": peer,
                                            "app": msg.get("app")}, None)
                got = await self._await_decision(s, reader)
                if got is None:
                    return                            # (finally: the app hears it's gone)
                ok, reply = got
                if not ok:
                    self._fail(peer)
                writer.write(protocol.pack(reply))
                await writer.drain()
                paired = False
                if ok:
                    self.on_event("pair_done", sid, {"device": reply.get("device")}, None)
                return
            if kind != "hello":
                self._fail(peer)
                return
            phone = self.check(msg.get("device"), msg.get("token"))
            if phone is None:
                self._fail(peer)
                writer.write(protocol.pack({"t": "denied", "why": "unknown",
                                            "text": "This PC doesn't know this phone (any more) - pair it again."}))
                await writer.drain()
                return
            s.phone = phone.id
            opened = True
            self.on_event("open", sid, {"phone": phone.id, "name": phone.name, "peer": peer,
                                        "app": msg.get("app"), "proto": msg.get("proto")}, None)
            while True:
                msg, blob = await protocol.read_frame(reader)
                s.last = time.monotonic()
                if msg["t"] == "ping":
                    writer.write(protocol.pack({"t": "pong"}))
                    continue
                self.on_event("msg", sid, msg, blob)
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.TimeoutError, ssl.SSLError, OSError):
            pass
        except protocol.FrameError as exc:
            log.info("phone link: %s sent nonsense (%s)", peer, exc)
        except Exception:  # noqa: BLE001
            log.exception("phone link: connection failed")
        finally:
            self._sessions.pop(sid, None)
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass
            if opened:
                self.on_event("closed", sid, None, None)
            if paired:                                # (a pairing that never reached the phone: the app forgets it)
                self.on_event("pair_gone", sid, None, None)

    def _write(self, sid: str, data: bytes, droppable: bool) -> None:
        s = self._sessions.get(sid)
        if s is None or s.writer.is_closing():
            return
        size = s.writer.transport.get_write_buffer_size()
        if droppable and size > DROP_ABOVE:
            return
        if size > MAX_BUFFER:
            log.info("phone link: %s is too far behind - disconnected", s.peer)
            self._close(sid)
            return
        s.writer.write(data)

    def _close(self, sid: str) -> None:
        s = self._sessions.get(sid)
        if s is not None:
            try:
                s.writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def _send_file(self, sid: str, req: Any, path: Path, name: str) -> None:
        s = self._sessions.get(sid)
        if s is None:
            return
        try:
            size = path.stat().st_size
            with open(path, "rb") as f:
                seq = 0
                while True:
                    chunk = f.read(protocol.CHUNK)
                    last = len(chunk) < protocol.CHUNK
                    if s.writer.is_closing():
                        return
                    s.writer.write(protocol.pack({"t": "file", "req": req, "name": name, "size": size, "seq": seq,
                                                  "last": last}, chunk))
                    await s.writer.drain()
                    seq += 1
                    if last:
                        break
        except OSError as exc:
            if not s.writer.is_closing():
                s.writer.write(protocol.pack({"t": "file_error", "req": req, "text": f"Couldn't read {name}: "
                                                                                      f"{exc.strerror or exc}"}))

    # ------------------------------------------------------------------ the app's download
    async def _start_http(self) -> None:
        last: Exception | None = None
        for p in (self.port + 1, 0):
            try:
                self._http = await asyncio.start_server(self._http_client, self.bind, p)
                self.apk_port = self._http.sockets[0].getsockname()[1]
                return
            except OSError as exc:
                last = exc
        raise last or OSError("no port")

    async def _http_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            peer = str((writer.get_extra_info("peername") or ("",))[0])
            try:
                near = ipaddress.ip_address(peer.split("%")[0])
                near_ok = near.is_private or near.is_loopback
            except ValueError:
                near_ok = False
            line = (await asyncio.wait_for(reader.readline(), 10)).decode("latin-1")
            while (await asyncio.wait_for(reader.readline(), 10)) not in (b"\r\n", b"\n", b""):
                pass
            parts = line.split()
            apk = self._apk
            if near_ok and len(parts) >= 2 and parts[0] in ("GET", "HEAD") and apk \
                    and parts[1] == f"/{apk[0]}/PixelCat.apk" and apk[1].is_file():
                size = apk[1].stat().st_size
                writer.write((f"HTTP/1.1 200 OK\r\nContent-Type: application/vnd.android.package-archive\r\n"
                              f"Content-Length: {size}\r\nContent-Disposition: attachment; filename=PixelCat.apk\r\n"
                              "Connection: close\r\n\r\n").encode("ascii"))
                if parts[0] == "GET":
                    with open(apk[1], "rb") as f:
                        while chunk := f.read(256 * 1024):
                            writer.write(chunk)
                            await writer.drain()
                log.info("phone link: the app was downloaded by %s", (writer.get_extra_info("peername") or ("?",))[0])
            else:
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        except (asyncio.TimeoutError, ConnectionError, OSError):
            pass
        finally:
            writer.close()


class _Discovery(asyncio.DatagramProtocol):
    def __init__(self, server: PhoneServer) -> None:
        self.server = server
        self.transport: Any = None

    def connection_made(self, transport: Any) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr: Any) -> None:
        try:
            text = data[:200].decode("ascii").strip()
        except UnicodeDecodeError:
            return
        parts = text.split()
        if len(parts) == 3 and " ".join(parts[:2]) == protocol.DISCOVER and parts[2] == self.server.pc_id:
            self.transport.sendto(f"{protocol.HERE} {self.server.pc_id} {self.server.port}".encode("ascii"), addr)


def default_bind() -> str:
    return os.environ.get("PIXELCAT_PHONE_BIND") or "0.0.0.0"


def default_port() -> int:
    try:
        return int(os.environ.get("PIXELCAT_PHONE_PORT") or protocol.PORT)
    except ValueError:
        return protocol.PORT
