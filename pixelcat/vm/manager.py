"""The cat's VM: what every part of it shares - the VM spaces, the VM's errors, where the agent comes from.

* VM spaces: each chat's own folder, shared with the VM (C:\\Cat in a Windows VM, /home/cat/Cat in the Linux
  one) - the VM's files, downloads, programs, finished work in result\\ (the cat delivers it into the
  workspace).  Every chat gets its own (named after the chat); any chat can open any space.  They live in
  %LOCALAPPDATA%\\PixelCat\\vm\\spaces.
* The VM itself (VirtualBox: starting, waking, watching, repairing, setting it up) is vboxmanager.py.
"""
from __future__ import annotations

import json
import secrets
import shutil
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

STALE_S = 20.0                 # no heartbeat this long: the VM's agent stopped answering
SPACE_DIRS = ("apps", "browser", "downloads", "files", "result")


class VmError(Exception):
    """The VM can't do it now - the message says why, in plain words."""


# ------------------------------------------------------------------ VM spaces
@dataclass
class Space:
    id: str
    name: str
    created: float
    used: float = 0.0


class Spaces:
    def __init__(self, root: Path) -> None:
        self.root = root

    def folder(self, sid: str) -> Path:
        if not sid or not all(c.isalnum() or c == "-" for c in sid):
            raise ValueError(f"not a VM space: {sid!r}")
        return self.root / sid

    def all(self) -> list[Space]:
        out = []
        if self.root.is_dir():
            for d in self.root.iterdir():
                try:
                    data = json.loads((d / "space.json").read_text(encoding="utf-8"))
                    out.append(Space(**{k: data[k] for k in ("id", "name", "created", "used") if k in data}))
                except (OSError, ValueError, TypeError, KeyError):
                    continue
        return sorted(out, key=lambda s: s.used or s.created, reverse=True)

    def get(self, sid: str | None) -> Space | None:
        return next((s for s in self.all() if s.id == sid), None) if sid else None

    def create(self, name: str) -> Space:
        sp = Space(time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2), (name or "VM space").strip()[:60],
                   time.time())
        d = self.folder(sp.id)
        for sub in SPACE_DIRS:
            (d / sub).mkdir(parents=True, exist_ok=True)
        self._write(sp)
        return sp

    def _write(self, sp: Space) -> None:
        (self.folder(sp.id) / "space.json").write_text(json.dumps(asdict(sp)), encoding="utf-8")

    def touch(self, sid: str) -> None:
        sp = self.get(sid)
        if sp is not None:
            sp.used = time.time()
            self._write(sp)

    def rename(self, sid: str, name: str) -> None:
        sp = self.get(sid)
        if sp is not None:
            sp.name = name.strip()[:60] or sp.name
            self._write(sp)

    def delete(self, sid: str) -> None:
        shutil.rmtree(self.folder(sid), ignore_errors=True)

    def size_mb(self, sid: str) -> float:
        total = 0
        for p in self.folder(sid).rglob("*"):
            try:
                total += p.stat().st_size if p.is_file() else 0
            except OSError:
                pass
        return total / 2 ** 20


# ------------------------------------------------------------------ the agent (a Windows VM)
def program_dir() -> Path | None:
    """The folder with PixelCat.exe that a Windows VM runs as its agent (a source run: dist\\, after build.py)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    dist = Path(__file__).resolve().parents[2] / "dist"
    return dist if (dist / "PixelCat.exe").exists() else None
