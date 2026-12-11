"""Admin rights for one chat: files in protected folders (work mode in Program Files...) and apps that
need admin rights.

The user decides, never the AI: the chat asks first (NOW / NO / ALWAYS - ALWAYS only for that kind of
thing and only in that chat, see ``PixelCatApp.admin_ok``).  The first yes starts this helper with admin
rights - Windows shows its own prompt (UAC) once - and it stays for that chat: it ends when the chat
changes, the cat quits or its parent is gone.  It is no shell: it only writes, copies, moves and deletes
files, makes folders and starts apps.  Its pipe only serves the process that started it (the other end's
process id is checked both ways), only this user, nothing from the network or from low-integrity
processes.  ``PIXELCAT_NO_ADMIN`` (tests) refuses Windows' prompt; tests start it without admin rights.
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import secrets
import shutil
import struct
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
adv = ctypes.WinDLL("advapi32", use_last_error=True)
H = wintypes.HANDLE
INVALID = H(-1).value
OPEN_EXISTING = 3
GENERIC_RW = 0x80000000 | 0x40000000
FILE_ADD_FILE, FILE_ADD_SUBDIRECTORY, DELETE = 0x2, 0x4, 0x10000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
SECURITY_SQOS_PRESENT, SECURITY_IDENTIFICATION = 0x00100000, 0x00010000
PIPE_ACCESS_DUPLEX, FILE_FLAG_FIRST_PIPE_INSTANCE, PIPE_REJECT_REMOTE_CLIENTS = 0x3, 0x00080000, 0x8
SYNCHRONIZE, PROCESS_QUERY_LIMITED_INFORMATION = 0x00100000, 0x1000
ERROR_FILE_NOT_FOUND, ERROR_ACCESS_DENIED, ERROR_PIPE_BUSY, ERROR_PIPE_CONNECTED = 2, 5, 231, 535
ERROR_CANCELLED = 1223
INFINITE = 0xFFFFFFFF
CONNECT_S = 120.0            # the user answers Windows' prompt meanwhile
MAX_FRAME = 96 * 1024 * 1024
OPS = ("ping", "write", "mkdir", "copy", "move", "delete", "start", "quit")


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p), ("bInheritHandle", wintypes.BOOL)]


def _api(dll: Any, name: str, res: Any, *args: Any) -> None:
    f = getattr(dll, name)
    f.argtypes, f.restype = list(args), res


_api(k32, "CreateFileW", H, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
     wintypes.DWORD, H)
_api(k32, "CloseHandle", wintypes.BOOL, H)
_api(k32, "ReadFile", wintypes.BOOL, H, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
_api(k32, "WriteFile", wintypes.BOOL, H, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
     ctypes.c_void_p)
_api(k32, "CreateNamedPipeW", H, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
     wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(SECURITY_ATTRIBUTES))
_api(k32, "ConnectNamedPipe", wintypes.BOOL, H, ctypes.c_void_p)
_api(k32, "DisconnectNamedPipe", wintypes.BOOL, H)
_api(k32, "WaitNamedPipeW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.DWORD)
_api(k32, "GetNamedPipeClientProcessId", wintypes.BOOL, H, ctypes.POINTER(wintypes.ULONG))
_api(k32, "GetNamedPipeServerProcessId", wintypes.BOOL, H, ctypes.POINTER(wintypes.ULONG))
_api(k32, "OpenProcess", H, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_api(k32, "WaitForSingleObject", wintypes.DWORD, H, wintypes.DWORD)
_api(k32, "GetProcessId", wintypes.DWORD, H)
_api(k32, "GetCurrentProcess", H)
_api(k32, "GetFileAttributesW", wintypes.DWORD, wintypes.LPCWSTR)
_api(k32, "LocalFree", ctypes.c_void_p, ctypes.c_void_p)
_api(adv, "OpenProcessToken", wintypes.BOOL, H, wintypes.DWORD, ctypes.POINTER(H))
_api(adv, "GetTokenInformation", wintypes.BOOL, H, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
     ctypes.POINTER(wintypes.DWORD))
_api(adv, "ConvertSidToStringSidW", wintypes.BOOL, ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR))
_api(adv, "ConvertStringSecurityDescriptorToSecurityDescriptorW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.DWORD,
     ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)


class AdminError(Exception):
    """Shown to the user and the model."""


# ---------------------------------------------------------------- does it need admin rights?
def _denied(path: Path, access: int) -> bool:
    """Would Windows refuse this access to this process (its rights as it runs now)?  Opens and closes a
    handle only - nothing is created or changed."""
    h = k32.CreateFileW(str(path), access, 7, None, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, None)
    if h in (None, INVALID):
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    k32.CloseHandle(h)
    return False


def _existing(p: Path) -> Path | None:
    for q in (p, *p.parents):
        if q.exists():
            return q
    return None


def _readonly(p: Path) -> bool:
    a = k32.GetFileAttributesW(str(p))
    return a != 0xFFFFFFFF and bool(a & 0x1) and not a & 0x10   # (a read-only FILE: not a question of rights)


def needs_admin(op: str, path: Path, to: Path | None = None) -> bool:
    """Would changing this need admin rights?  ``op``: write (create or replace a file), mkdir, move (to ``to``),
    copy (a file to ``path``), delete.  Only Windows' own "access denied" counts - anything else (gone, in use,
    a network folder) isn't a question of admin rights."""
    try:
        if op in ("write", "copy"):
            d = _existing(path.parent)
            if d is not None and _denied(d, FILE_ADD_FILE):
                return True
            return path.is_file() and not _readonly(path) and _denied(path, DELETE)   # (replaced: like a delete)
        if op == "mkdir":
            d = _existing(path.parent)
            return d is not None and _denied(d, FILE_ADD_SUBDIRECTORY)
        if op == "move" and to is not None:
            if not _readonly(path) and _denied(path, DELETE):
                return True
            d = _existing(to.parent)
            return d is not None and _denied(d, FILE_ADD_SUBDIRECTORY if path.is_dir() else FILE_ADD_FILE)
        if op == "delete":
            return not _readonly(path) and _denied(path, DELETE)
    except OSError:
        return False
    return False


def folder_needs_admin(folder: Path) -> bool:
    """Is changing things in this folder for admins only (Program Files...)?"""
    try:
        return folder.is_dir() and _denied(folder, FILE_ADD_FILE)
    except OSError:
        return False


# ---------------------------------------------------------------- the pipe (length + JSON frames)
def _read_exact(h: int, n: int) -> bytes:
    out = bytearray()
    while len(out) < n:
        size = min(n - len(out), 1 << 16)
        buf = ctypes.create_string_buffer(size)
        got = wintypes.DWORD()
        if not k32.ReadFile(h, buf, size, ctypes.byref(got), None) or got.value == 0:
            raise EOFError("the line was closed")
        out += buf.raw[:got.value]
    return bytes(out)


def _write_all(h: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        chunk = bytes(view[:1 << 16])
        done = wintypes.DWORD()
        if not k32.WriteFile(h, chunk, len(chunk), ctypes.byref(done), None) or done.value == 0:
            raise EOFError("the line was closed")
        view = view[done.value:]


def _send(h: int, obj: dict[str, Any]) -> None:
    data = json.dumps(obj).encode("utf-8")
    _write_all(h, struct.pack("<I", len(data)) + data)


def _recv(h: int) -> dict[str, Any]:
    (n,) = struct.unpack("<I", _read_exact(h, 4))
    if n > MAX_FRAME:
        raise EOFError("too big")
    obj = json.loads(_read_exact(h, n).decode("utf-8"))
    if not isinstance(obj, dict):
        raise EOFError("not a request")
    return obj


def _user_sid() -> str:
    tok = H()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x8, ctypes.byref(tok)):
        raise OSError(ctypes.get_last_error(), "no token")
    try:
        size = wintypes.DWORD()
        adv.GetTokenInformation(tok, 1, None, 0, ctypes.byref(size))            # TokenUser
        buf = ctypes.create_string_buffer(size.value)
        if not adv.GetTokenInformation(tok, 1, buf, size, ctypes.byref(size)):
            raise OSError(ctypes.get_last_error(), "no user")
        psid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        text = wintypes.LPWSTR()
        if not adv.ConvertSidToStringSidW(psid, ctypes.byref(text)):
            raise OSError(ctypes.get_last_error(), "no SID")
        try:
            return str(text.value)
        finally:
            k32.LocalFree(text)
    finally:
        k32.CloseHandle(tok)


def make_pipe(name: str) -> int:
    """The helper's end: only this user (and SYSTEM) may open it, from medium integrity up (the cat as it
    normally runs - not sandboxed low-integrity processes), never from the network, one client."""
    sd = ctypes.c_void_p()
    sddl = f"D:P(A;;GA;;;{_user_sid()})(A;;GA;;;SY)S:(ML;;NW;;;ME)"
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None):
        raise OSError(ctypes.get_last_error(), "no security descriptor")
    try:
        sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), sd, False)
        h = k32.CreateNamedPipeW(name, PIPE_ACCESS_DUPLEX | FILE_FLAG_FIRST_PIPE_INSTANCE, PIPE_REJECT_REMOTE_CLIENTS,
                                 1, 1 << 16, 1 << 16, 0, ctypes.byref(sa))
    finally:
        k32.LocalFree(sd)
    if h in (None, INVALID):
        raise OSError(ctypes.get_last_error(), "the pipe can't be made")
    return int(h)


# ---------------------------------------------------------------- the helper (runs with admin rights)
def _local(text: Any) -> Path:
    s = str(text or "")
    if len(s) < 3 or not (s[0].isalpha() and s[1:3] in (":\\", ":/")) or "\x00" in s:
        raise ValueError(f"not a full local path: {s[:80]}")
    p = Path(s).resolve()
    windir = Path(os.environ.get("WINDIR") or r"C:\Windows").resolve()
    if p == windir or windir in p.parents:
        raise ValueError("never in Windows' own folder")
    from ..llm.adminpart import default_root

    adm = default_root().resolve()
    if p == adm or adm in p.parents:
        raise ValueError("never in the long-term tasks' admin parts (only their own setup changes them)")
    return p


def _changeable(p: Path, written: bool = False) -> Path:
    """Never git's own folder; a file that gets written is never a program or system file (as files.py)."""
    from ..llm import files

    if ".git" in (part.lower() for part in p.parts):
        raise ValueError("never in git's own folder (.git)")
    if written:
        files.check_writable_name(p)
    return p


def _do(req: dict[str, Any]) -> dict[str, Any]:
    op = req.get("op")
    if op == "ping":
        return {"ok": True, "pid": os.getpid()}
    if op == "write":
        p = _changeable(_local(req.get("path")), written=True)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".pixelcat-tmp")
        tmp.write_bytes(base64.b64decode(str(req.get("data") or "")))
        tmp.replace(p)                                   # (atomic: never half-written)
    elif op == "mkdir":
        _changeable(_local(req.get("path"))).mkdir(parents=True, exist_ok=False)
    elif op == "copy":
        src, dst = _local(req.get("src")), _changeable(_local(req.get("dst")), written=True)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    elif op == "move":
        src = _changeable(_local(req.get("src")))
        dst = _changeable(_local(req.get("dst")), written=src.is_file())
        if dst.exists():
            raise FileExistsError(f"{dst} exists already")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
    elif op == "delete":
        p = _changeable(_local(req.get("path")))
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()
    elif op == "start":
        target = req.get("target")
        if isinstance(target, list) and target and all(isinstance(t, str) for t in target):
            subprocess.Popen(target, close_fds=True)
        elif isinstance(target, str) and target:
            os.startfile(target)                         # (a Start-menu shortcut or a program)
        else:
            raise ValueError("no app")
    elif op != "quit":
        raise ValueError(f"unknown request {op!r}")
    return {"ok": True}


def serve(name: str, parent: int) -> int:
    """``PixelCat.exe --admin-helper <pipe> <pid>``: answers the cat (process ``parent``) until it says quit,
    closes the line or exits."""
    hp = k32.OpenProcess(SYNCHRONIZE, False, parent)
    if not hp:
        return 2

    def watch_parent() -> None:
        k32.WaitForSingleObject(hp, INFINITE)
        os._exit(0)

    threading.Thread(target=watch_parent, daemon=True).start()
    connected = threading.Event()

    def give_up() -> None:
        if not connected.wait(CONNECT_S):
            os._exit(3)

    threading.Thread(target=give_up, daemon=True).start()
    h = make_pipe(name)
    while True:
        ok = k32.ConnectNamedPipe(h, None) or ctypes.get_last_error() == ERROR_PIPE_CONNECTED
        pid = wintypes.ULONG()
        if ok and k32.GetNamedPipeClientProcessId(h, ctypes.byref(pid)) and pid.value == parent:
            break
        k32.DisconnectNamedPipe(h)                       # (someone else: not served)
    connected.set()
    try:
        while True:
            try:
                req = _recv(h)
            except (EOFError, ValueError):
                return 0
            try:
                reply = _do(req)
            except Exception as exc:  # noqa: BLE001 - told to the cat, which tells the user
                reply = {"ok": False, "error": str(exc) or type(exc).__name__}
            _send(h, reply)
            if req.get("op") == "quit":
                return 0
    finally:
        k32.CloseHandle(h)


# ---------------------------------------------------------------- the cat's end
def _program() -> tuple[str, list[str]]:
    """How to start Pixel Cat itself: the exe - or from source, Python with main.py (pythonw: no console)."""
    if getattr(sys, "frozen", False):
        return sys.executable, []
    exe = Path(sys.executable)
    quiet = exe.with_name("pythonw.exe")
    return str(quiet if quiet.is_file() else exe), [str(Path(__file__).resolve().parents[2] / "main.py")]


def launch_elevated(args: list[str]) -> int:
    """Windows' admin prompt (UAC) starts the helper: the user's own yes.  Returns its process handle."""
    if os.environ.get("PIXELCAT_NO_ADMIN"):
        raise AdminError("admin rights are switched off here (PIXELCAT_NO_ADMIN)")
    from .control import SEE_MASK_NOCLOSEPROCESS, SHELLEXECUTEINFOW, _shell32

    ole32 = ctypes.windll.ole32
    init = ole32.CoInitializeEx(None, 0x2 | 0x4)         # (apartment, no OLE1 DDE - as ShellExecuteEx wants)
    try:
        exe, pre = _program()
        info = SHELLEXECUTEINFOW()
        info.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
        info.fMask = SEE_MASK_NOCLOSEPROCESS | 0x100     # (SEE_MASK_NOASYNC: done before it returns)
        info.lpVerb, info.lpFile = "runas", exe
        info.lpParameters = subprocess.list2cmdline([*pre, *args])
        info.nShow = 0
        if not _shell32.ShellExecuteExW(ctypes.byref(info)):
            err = ctypes.get_last_error()
            raise AdminError("you said no to Windows' admin prompt - nothing was done" if err == ERROR_CANCELLED
                             else f"Windows didn't start it (error {err})")
        if not info.hProcess:
            raise AdminError("Windows didn't start it")
        return int(info.hProcess)
    finally:
        if init in (0, 1):
            ole32.CoUninitialize()


def launch_plain(args: list[str]) -> int:
    """Tests: the same helper without admin rights (no prompt)."""
    exe, pre = _program()
    proc = subprocess.Popen([exe, *pre, *args], creationflags=0x08000000, close_fds=True)
    h = k32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, proc.pid)
    if not h:
        raise AdminError("the helper didn't start")
    return int(h)


def _ours(server: int, launched: int) -> bool:
    """The pipe's other end is the process we started - or its child (the packaged exe's starter and a
    venv's python.exe run the real program as their child)."""
    if server == launched:
        return True
    from .control import list_processes

    return any(p.pid == server and p.ppid == launched for p in list_processes())


def connect(name: str, proc: int, timeout: float = CONNECT_S) -> int:
    """Open the helper's pipe once it's there - only if the other end is the helper we started."""
    end = time.monotonic() + timeout
    launched = int(k32.GetProcessId(proc))
    while True:
        if k32.WaitForSingleObject(proc, 0) == 0:
            raise AdminError("the admin helper stopped right away")
        h = k32.CreateFileW(name, GENERIC_RW, 0, None, OPEN_EXISTING, SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION,
                            None)
        if h not in (None, INVALID):
            break
        err = ctypes.get_last_error()
        if time.monotonic() > end:
            raise AdminError("the admin helper didn't answer")
        if err == ERROR_PIPE_BUSY:
            k32.WaitNamedPipeW(name, 300)
        elif err == ERROR_FILE_NOT_FOUND:
            time.sleep(0.1)
        else:
            raise AdminError(f"can't reach the admin helper (error {err})")
    spid = wintypes.ULONG()
    if not k32.GetNamedPipeServerProcessId(h, ctypes.byref(spid)) or not _ours(int(spid.value), launched):
        k32.CloseHandle(h)
        raise AdminError("something else answered instead of the admin helper - refused")
    return int(h)


class AdminHelper:
    """The cat's side: ``start`` (blocking - Windows' prompt), ``call``, ``stop``.  Thread-safe: tools run on
    their own threads; ``stop`` never waits for a request in progress (it stops right after it)."""

    def __init__(self, launcher: Callable[[list[str]], int] | None = None) -> None:
        self.launcher = launcher or launch_elevated
        self._lock = threading.Lock()
        self._pipe: int | None = None
        self._proc: int | None = None
        self._gen = 0
        self._stop_after = False

    @property
    def running(self) -> bool:
        proc = self._proc
        return self._pipe is not None and proc is not None and k32.WaitForSingleObject(proc, 0) != 0

    def start(self) -> None:
        with self._lock:
            if self.running:
                return
            self._close()
            gen, self._stop_after = self._gen, False
            name = rf"\\.\pipe\PixelCat-admin-{os.getpid()}-{secrets.token_hex(12)}"
            proc = self.launcher(["--admin-helper", name, str(os.getpid())])
            try:
                pipe = connect(name, proc)
            except Exception:
                k32.CloseHandle(proc)
                raise
            self._pipe, self._proc = pipe, proc
            if gen != self._gen:                         # (the chat changed meanwhile: not for this one)
                self._quit()
                raise AdminError("stopped - the chat changed")
            self._ask({"op": "ping"})

    def call(self, op: str, **args: Any) -> dict[str, Any]:
        if op not in OPS:
            raise AdminError(f"unknown request {op}")
        with self._lock:
            try:
                return self._ask({"op": op, **args})
            finally:
                if self._stop_after:
                    self._quit()

    def write(self, path: Path, data: bytes) -> None:
        self.call("write", path=str(path), data=base64.b64encode(data).decode("ascii"))

    def stop(self) -> None:
        """The chat ends: the helper goes (now, or right after the request it is doing)."""
        self._gen += 1
        if self._lock.acquire(blocking=False):
            try:
                self._quit()
            finally:
                self._lock.release()
        else:
            self._stop_after = True

    # (with the lock held)
    def _ask(self, req: dict[str, Any]) -> dict[str, Any]:
        if self._pipe is None:
            raise AdminError("the admin helper isn't running")
        try:
            _send(self._pipe, req)
            reply = _recv(self._pipe)
        except (OSError, EOFError, ValueError):
            self._close()
            raise AdminError("the admin helper stopped") from None
        if not reply.get("ok"):
            raise AdminError(str(reply.get("error") or "it didn't work"))
        return reply

    def _quit(self) -> None:
        if self._pipe is not None:
            try:
                _send(self._pipe, {"op": "quit"})
                _recv(self._pipe)
            except (OSError, EOFError, ValueError):
                pass
        self._close()
        self._stop_after = False

    def _close(self) -> None:
        for h in (self._pipe, self._proc):
            if h is not None:
                k32.CloseHandle(h)
        self._pipe = self._proc = None
