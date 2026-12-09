"""The link between the cat (on the PC) and its agent inside a Windows VM: a mailbox in a shared folder.

No network, no ports, no firewall rules - VirtualBox shares one folder of the PC with the VM, and
both sides read and write small files there (each written to a temporary name first and then renamed,
so the other side never reads half a file):

* ``inbox.json``           - what the cat asks the agent to do (a tool, a download...): every request it
                             hasn't answered yet, in ONE file the agent reads by name.  (Inside a VM the
                             shared folder is a network share whose listing Windows may refresh only every
                             ~20 s - new request files were seen that late.)
* ``to_host/<seq>.json``   - the agent's answers (read by the cat on its own disk: no delay)
* ``beat.json``            - the agent's heartbeat: a counter that goes up every second, its state
                             ("ready", "busy", "user" = the user is using the VM right now) and what it does
* ``frame.jpg``            - the latest live picture of the VM's screen (only while someone watches)
* ``activity.jsonl``       - what the agent did, one line per step (for summaries)
* ``host.json``            - the cat's wishes: live pictures on/off and how often, when the user counts as idle

The heartbeat's age is measured with the PC's own clock (when the counter last changed), never by
comparing the two machines' clocks.
"""
from __future__ import annotations

import itertools
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

REQ, RES = "to_guest", "to_host"
BEAT, FRAME, ACTIVITY, HOST, INBOX = "beat.json", "frame.jpg", "activity.jsonl", "host.json", "inbox.json"


class LinkError(Exception):
    """The agent didn't answer (``gone``: it stopped beating)."""

    def __init__(self, message: str, gone: bool = False) -> None:
        super().__init__(message)
        self.gone = gone


def _replace(tmp: Path, dest: Path) -> None:
    for attempt in range(40):               # (the other side or a virus scanner may hold it a moment)
        try:
            os.replace(tmp, dest)
            return
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.025)


def write_json(path: Path, data: Any) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    _replace(tmp, path)


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


class HostLink:
    """The cat's end."""

    def __init__(self, folder: Path) -> None:
        self.folder = Path(folder)
        self._n = itertools.count(1)
        self._beat_n: Any = None
        self._beat_seen = 0.0
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[float, dict[str, Any]]] = {}   # seq -> (sent at, request) - in the inbox

    def reset(self) -> None:
        """A fresh session: no old requests, answers, pictures or heartbeat."""
        for d in (REQ, RES):
            (self.folder / d).mkdir(parents=True, exist_ok=True)
            for f in (self.folder / d).iterdir():
                f.unlink(missing_ok=True)
        for name in (BEAT, FRAME, "agent-refused.txt"):
            (self.folder / name).unlink(missing_ok=True)
        self._beat_n, self._beat_seen = None, 0.0
        with self._lock:
            self._pending.clear()
            self._write_inbox()

    def _write_inbox(self) -> None:
        """All requests the agent hasn't answered, in ONE file it reads by name (inside a VM a shared folder's
        listing may be refreshed only every ~20 s - new files would be seen that late)."""
        now = time.monotonic()
        for seq in [s for s, (t, r) in self._pending.items() if r["cmd"] in ("cancel", "quit") and now - t > 30]:
            del self._pending[seq]                     # (nothing answers those)
        write_json(self.folder / INBOX, {"reqs": [r for _t, r in sorted(self._pending.values(),
                                                                         key=lambda x: x[1]["seq"])]})

    def settings(self, **values: Any) -> None:
        with self._lock:
            data = read_json(self.folder / HOST) or {}
            data.update(values)
            write_json(self.folder / HOST, data)

    def beat(self) -> dict[str, Any] | None:
        """The agent's last heartbeat with ``age`` (seconds since it last changed, on the PC's clock) -
        None: it never beat in this session."""
        b = read_json(self.folder / BEAT)
        now = time.monotonic()
        if not isinstance(b, dict):
            return None if self._beat_n is None else {"state": "?", "age": now - self._beat_seen}
        if b.get("n") != self._beat_n:
            self._beat_n, self._beat_seen = b.get("n"), now
        b["age"] = now - self._beat_seen
        return b

    def send(self, cmd: str, args: dict[str, Any]) -> str:
        seq = f"{int(time.time() * 1000):013d}-{next(self._n):05d}"
        with self._lock:
            self._pending[seq] = (time.monotonic(), {"seq": seq, "cmd": cmd, "args": args})
            self._write_inbox()
        return seq

    def answer(self, seq: str) -> dict[str, Any] | None:
        p = self.folder / RES / f"{seq}.json"
        data = read_json(p)
        if data is None:
            return None
        p.unlink(missing_ok=True)
        with self._lock:
            if self._pending.pop(seq, None) is not None:
                self._write_inbox()
        return data

    def call(self, cmd: str, args: dict[str, Any], timeout: float = 120.0, stale_s: float = 20.0,
             cancel: threading.Event | None = None, waiting: Callable[[str], None] | None = None) -> dict[str, Any]:
        """Ask the agent and wait for its answer.  While the user is using the VM the agent waits for them
        (that doesn't count against ``timeout``; ``waiting`` hears about it).  Raises LinkError when the
        agent stops beating or doesn't answer in time."""
        seq = self.send(cmd, args)
        start = time.monotonic()
        paused = 0.0
        told = ""
        while True:
            res = self.answer(seq)
            if res is not None:
                return res
            if cancel is not None and cancel.is_set():
                self._drop(seq)
                self.send("cancel", {"seq": seq})
                raise LinkError("stopped")
            b = self.beat()
            if b is not None and b.get("age", 0) > stale_s:
                self._drop(seq)
                raise LinkError("the VM stopped answering", gone=True)
            state = (b or {}).get("state", "")
            if state == "user":
                paused += 0.05
            if waiting is not None and state != told and state in ("user", "busy", "ready"):
                told = state
                waiting(state)
            if time.monotonic() - start - paused > timeout:
                self._drop(seq)
                self.send("cancel", {"seq": seq})
                raise LinkError(f"the VM didn't finish '{cmd}' in {timeout:.0f} s")
            time.sleep(0.05)

    def _drop(self, seq: str) -> None:
        with self._lock:
            if self._pending.pop(seq, None) is not None:
                self._write_inbox()

    def frame(self) -> tuple[bytes, float] | None:
        p = self.folder / FRAME
        try:
            return p.read_bytes(), p.stat().st_mtime
        except OSError:
            return None

    def activity(self, n: int = 30) -> list[dict[str, Any]]:
        try:
            lines = (self.folder / ACTIVITY).read_text(encoding="utf-8").splitlines()[-n:]
        except OSError:
            return []
        out = []
        for ln in lines:
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
        return out


class GuestLink:
    """The agent's end (inside the VM)."""

    def __init__(self, folder: Path) -> None:
        self.folder = Path(folder)
        (self.folder / REQ).mkdir(parents=True, exist_ok=True)
        (self.folder / RES).mkdir(parents=True, exist_ok=True)
        self._n = 0
        self._seen: dict[str, None] = {}                 # requests already taken (oldest first, bounded)

    def requests(self) -> list[dict[str, Any]]:
        """New requests, oldest first - from the inbox file, read by name (fast in a shared folder)."""
        data = read_json(self.folder / INBOX)
        out = []
        for r in (data or {}).get("reqs") or []:
            seq = str(r.get("seq") or "")
            if not seq or seq in self._seen:
                continue
            self._seen[seq] = None
            out.append(r)
        while len(self._seen) > 2000:
            del self._seen[next(iter(self._seen))]
        return out

    def reply(self, seq: str, data: dict[str, Any]) -> None:
        write_json(self.folder / RES / f"{seq}.json", data)

    def beat(self, state: str, what: str = "", **extra: Any) -> None:
        self._n += 1
        write_json(self.folder / BEAT, {"n": self._n, "state": state, "what": what, "pid": os.getpid(), **extra})

    def host(self) -> dict[str, Any]:
        return read_json(self.folder / HOST) or {}

    def put_frame(self, jpeg: bytes) -> None:
        tmp = self.folder / (FRAME + ".tmp")
        tmp.write_bytes(jpeg)
        _replace(tmp, self.folder / FRAME)

    def log(self, **entry: Any) -> None:
        entry.setdefault("t", time.strftime("%H:%M:%S"))
        with (self.folder / ACTIVITY).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
