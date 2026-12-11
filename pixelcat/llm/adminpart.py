"""A long-term task's ADMIN PART: a small Python script the user approved that runs WITH ADMIN RIGHTS - without
asking again - each time the task's check fires.  Split: the check itself (built-in or a check script) always runs
with the user's normal rights; only this part is elevated, and only when the check found something.

How it gets admin rights without a prompt each time (the user chose this): on approval Windows asks ONCE (UAC) and
Pixel Cat, elevated, sets it up (``install``):
* ``C:\\Program Files\\PixelCat`` - Windows' own Program Files, asked from Windows (never the environment, which the
  user's programs can change).  Only admins can change it; normal programs can't even create folders there.  In it:
  a copy of Pixel Cat (``runner``), each approved script with its SHA-256 (``tasks\\<user>\\task-<id>``) and ``tmp``.
* A Windows scheduled task ``\\PixelCat\\<user> task <id>``: the user, highest privileges, only while they're signed
  in, no trigger of its own.  ``cmd /d`` (no AutoRun) sets TMP/TEMP to the admin-only ``tmp`` (the copy unpacks
  itself there, not in the user's Temp) and starts the copy with ``--run-admin <id>``.
When the check fires, the cat starts that scheduled task (no prompt) and waits for its ``last.json``.  Nothing the
user - or a program running as them - can change is used with admin rights: not the cat's own exe, not its data,
no input (the admin part finds out itself what to do; it may be started any time - with nothing to do it does
nothing).  The runner checks the script against the approved SHA-256 before every run.  Deleting the task removes
it (Windows asks once); if the user says no there, it's switched off by a marker in the user's data (which can
only stop it, never start anything).  Running from source (development) only works with a test folder.
"""
from __future__ import annotations

import ctypes
import io
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

from .. import paths
from . import checkscript

log = logging.getLogger(__name__)

TIMEOUT = 30 * 60                  # seconds an admin part may take (installers)
MIN_EXPLAIN = 60                   # characters: the AI's step-by-step explanation
NO_WINDOW = 0x08000000
FOLDERID_PROGRAM_FILES = "905E63B6-C1BF-494E-B29C-65B732D3D21A"
GUIDE = ("ADMIN PART (admin_script, optional, any trigger): when the work needs ADMIN RIGHTS (installing or updating a "
         "program for all users, a service, Program Files, system settings), add admin_script - Python like a check "
         "script - and admin_explain: step by step, honestly, what it downloads, runs, changes and deletes (the user "
         "reads it and the whole script before saying yes). It runs WITH ADMIN RIGHTS, without asking again, each "
         "time the task's check fires - the check itself stays without admin rights. It gets NO input: it finds out "
         "itself what to do and does nothing when there's nothing to do (it may be started any time). NEVER run, "
         "install or load files from folders the user can change (Downloads, Desktop, Temp, their user folder): "
         "download into PIXELCAT_ADMIN_DIR (only admins can change it) and check the file (the publisher's SHA-256) "
         "before running it. PATH only has Windows' own folders - give other programs with their full path. It "
         "remembers between runs in PIXELCAT_ADMIN_STATE (JSON). Print 'WAKE: <what it did>'. At most 30 minutes.")
OK, NOT_ADMIN, WRONG_USER, BAD_SCRIPT, NO_SCHEDULER, ODD_FOLDER, FAILED = 0, 10, 11, 12, 13, 14, 15
MESSAGES = {NOT_ADMIN: "it didn't get admin rights", WRONG_USER: "Windows gave the admin rights to another account "
            "(on a work PC an admin typed their password) - an admin part has to run as you, so this needs an account "
            "that is an administrator itself", BAD_SCRIPT: "the script changed between your yes and the setup - "
            "nothing was set up", NO_SCHEDULER: "Windows' Task Scheduler didn't take it",
            ODD_FOLDER: "C:\\Program Files\\PixelCat looks odd (a link to somewhere else) - nothing was set up",
            FAILED: "the setup failed (see Pixel Cat's log)"}


class AdminPartError(Exception):
    """Shown to the user and the AI."""


# ---------------------------------------------------------------- where (asked from Windows itself)
_pf: Path | None = None


def program_files() -> Path:
    """Windows' Program Files folder - from Windows (SHGetKnownFolderPath), never from the environment."""
    global _pf
    if _pf is None:
        import uuid

        guid = (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(FOLDERID_PROGRAM_FILES).bytes_le)
        out = ctypes.c_wchar_p()
        fn = ctypes.windll.shell32.SHGetKnownFolderPath
        fn.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p)]
        fn.restype = ctypes.c_long
        if fn(ctypes.byref(guid), 0, None, ctypes.byref(out)) != 0 or not out.value:
            raise AdminPartError("Windows didn't say where Program Files is")
        _pf = Path(out.value)
        ctypes.windll.ole32.CoTaskMemFree(out)
    return _pf


def system_dir() -> Path:
    buf = ctypes.create_unicode_buffer(260)
    ctypes.windll.kernel32.GetSystemDirectoryW(buf, 260)
    return Path(buf.value or r"C:\Windows\System32")


def default_root() -> Path:
    return program_files() / "PixelCat"


def user_sid() -> str:
    from ..desktop.adminhelper import _user_sid

    return _user_sid()


def off_marker(tid: int) -> Path:
    """In the user's data: the user switched this admin part off (it can only stop it, never start anything)."""
    return paths.data_dir() / "checks" / "admin-off" / f"task-{tid}"


@dataclass
class Layout:
    root: Path
    sid: str

    @property
    def runner(self) -> Path:
        return self.root / "runner" / "PixelCat.exe"

    @property
    def tmp(self) -> Path:
        return self.root / "tmp"

    @property
    def user_dir(self) -> Path:
        return self.root / "tasks" / self.sid

    def task_dir(self, tid: int) -> Path:
        return self.user_dir / f"task-{int(tid)}"

    def task_name(self, tid: int) -> str:
        return rf"\PixelCat\{self.sid} task {int(tid)}"

    def action(self, tid: int) -> tuple[str, str]:
        """The scheduled task's program and arguments: cmd /d (no AutoRun) - TMP/TEMP admin-only - the copy."""
        tmp = str(self.tmp)
        return (str(system_dir() / "cmd.exe"),
                f'/d /c set "TMP={tmp}"& set "TEMP={tmp}"& "{self.runner}" --run-admin {int(tid)}')


def task_xml(lay: Layout, tid: int, title: str) -> str:
    cmd, args = lay.action(tid)
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Author>Pixel Cat</Author>
    <Description>{escape(f"Pixel Cat: the admin part of your long-term task “{title}” - approved by you. It runs only when the task's check fires.")}</Description>
  </RegistrationInfo>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(lay.sid)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT{TIMEOUT // 60 + 10}M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(cmd)}</Command>
      <Arguments>{escape(args)}</Arguments>
    </Exec>
  </Actions>
</Task>
"""


# ---------------------------------------------------------------- the elevated side (``--admin-part ...``)
def _elevated() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except OSError:
        return False


def _is_link(p: Path) -> bool:
    try:
        return bool(os.lstat(p).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except FileNotFoundError:
        return False


def _run(cmd: list[str], timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=NO_WINDOW, stdin=subprocess.DEVNULL)


def _secure(root: Path) -> None:
    """Only admins can change anything in it: owner Administrators; SYSTEM and Administrators full, Users read and
    run, OWNER RIGHTS read and run (a file the elevated part makes may be owned by the user's account - this takes
    away an owner's right to loosen its permissions).  Everything in it inherits that."""
    icacls = str(system_dir() / "icacls.exe")
    steps = ([str(root), "/setowner", "*S-1-5-32-544", "/T", "/C", "/Q"], [str(root), "/reset", "/T", "/C", "/Q"],
             [str(root), "/inheritance:r", "/grant:r", "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F",
              "*S-1-5-32-545:(OI)(CI)RX", "*S-1-3-4:(OI)(CI)RX", "/C", "/Q"])
    for args in steps:
        r = _run([icacls, *args], 300)
        if r.returncode != 0:
            raise OSError(f"icacls {args[1]}: {r.stdout.decode('utf-8', 'replace')[-200:]}")


def _file_sha(p: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_runner(lay: Layout) -> None:
    src, dst = Path(sys.executable), lay.runner
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_file() and _file_sha(dst) == _file_sha(src):
        return
    tmp = dst.with_name(dst.name + ".new")
    shutil.copyfile(src, tmp)
    try:
        os.replace(tmp, dst)
    except PermissionError:                       # (an admin part runs right now - the old copy works as well)
        tmp.unlink(missing_ok=True)


def install(lay: Layout, tid: int, sha: str, spec: Path, test: bool = False) -> int:
    """Elevated: the approved admin part into the admin-only folder + its scheduled task.  ``sha``: what the user
    approved (on the command line Windows started this with - a spec file changed meanwhile is refused)."""
    if not test:
        if not _elevated():
            return NOT_ADMIN
        if user_sid() != lay.sid:
            return WRONG_USER
    try:
        data = json.loads(spec.read_text(encoding="utf-8"))
        source = checkscript.check_source(str(data["source"]))
    except (OSError, ValueError, KeyError, checkscript.CheckError):
        return BAD_SCRIPT
    if checkscript.sha(source) != sha:
        return BAD_SCRIPT
    try:
        for p in (lay.root, lay.root / "tasks", lay.user_dir, lay.task_dir(tid), lay.runner.parent, lay.tmp):
            if _is_link(p):
                return ODD_FOLDER
        for p in (lay.task_dir(tid), lay.runner.parent, lay.tmp):
            p.mkdir(parents=True, exist_ok=True)
        if not test:
            _secure(lay.root)
            _copy_runner(lay)
        d = lay.task_dir(tid)
        for old in ("last.json", "state.json"):
            (d / old).unlink(missing_ok=True)
        shutil.rmtree(d / "work", ignore_errors=True)
        (d / "admin.py").write_text(source, encoding="utf-8")
        (d / "approved.json").write_text(json.dumps({"sha": sha, "title": str(data.get("title") or "")[:80],
                                                     "explain": str(data.get("explain") or "")[:3000],
                                                     "set_up": time.time()}, ensure_ascii=False), encoding="utf-8")
        if not test:
            xml = d / "task.xml"
            xml.write_text(task_xml(lay, tid, str(data.get("title") or "")), encoding="utf-16")
            try:
                r = _run([str(system_dir() / "schtasks.exe"), "/create", "/tn", lay.task_name(tid), "/xml", str(xml),
                          "/f"])
            finally:
                xml.unlink(missing_ok=True)
            if r.returncode != 0:
                log.error("schtasks /create: %s", r.stderr.decode("utf-8", "replace")[-300:])
                return NO_SCHEDULER
    except Exception:  # noqa: BLE001 - told to the cat by the exit code
        log.exception("admin part #%d: setup failed", tid)
        return FAILED
    log.info("admin part #%d set up in %s", tid, lay.task_dir(tid))
    return OK


def remove(lay: Layout, tids: list[int] | None, test: bool = False) -> int:
    """Elevated: these admin parts (None: all of this user's) - their scheduled tasks and folders; what's left of the
    folder once nobody uses it."""
    if not test:
        if not _elevated():
            return NOT_ADMIN
        if user_sid() != lay.sid:
            return WRONG_USER
    if any(_is_link(p) for p in (lay.root, lay.root / "tasks", lay.user_dir)):
        return ODD_FOLDER
    if tids is None:
        tids = [int(p.name[5:]) for p in lay.user_dir.glob("task-*") if p.name[5:].isdigit()]
    for tid in tids:
        if not test:
            _run([str(system_dir() / "schtasks.exe"), "/delete", "/tn", lay.task_name(tid), "/f"])
        shutil.rmtree(lay.task_dir(tid), ignore_errors=True)
    try:
        if lay.user_dir.is_dir() and not any(lay.user_dir.iterdir()):
            lay.user_dir.rmdir()
        tasks = lay.root / "tasks"
        if tasks.is_dir() and not any(tasks.iterdir()):
            for p in (lay.runner.parent, lay.tmp):
                shutil.rmtree(p, ignore_errors=True)
            tasks.rmdir()
            lay.root.rmdir()
            if not test:
                _drop_scheduler_folder()
    except OSError:
        pass                                      # (the copy may be running - it goes the next time)
    log.info("admin parts removed: %s", tids)
    return OK


def _drop_scheduler_folder() -> None:
    """Task Scheduler's empty \\PixelCat folder goes with the last admin part (best effort)."""
    try:
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        try:
            svc = win32com.client.Dispatch("Schedule.Service")
            svc.Connect()
            if svc.GetFolder("\\PixelCat").GetTasks(1).Count == 0:
                svc.GetFolder("\\").DeleteFolder("PixelCat", 0)
            del svc                               # (COM objects go before COM does)
        finally:
            pythoncom.CoUninitialize()
    except Exception:  # noqa: BLE001 - only an empty folder in Task Scheduler
        log.debug("Task Scheduler's PixelCat folder stays", exc_info=True)


def main(argv: list[str], root_arg: str = "") -> int:
    """``PixelCat.exe --admin-part install <id> <sha> <sid> <spec>`` / ``remove <id> <sid>`` / ``purge <sid>`` -
    started by the cat through Windows' admin prompt.  ``root_arg``: tests only (from source, never the built exe)."""
    test = not getattr(sys, "frozen", False)
    if test and not root_arg:
        return FAILED
    try:
        if argv[0] == "install":
            tid, sha, sid, spec = int(argv[1]), argv[2], argv[3], Path(argv[4])
            return install(Layout(Path(root_arg) if test else default_root(), sid), tid, sha, spec, test)
        if argv[0] == "remove":
            return remove(Layout(Path(root_arg) if test else default_root(), argv[2]), [int(argv[1])], test)
        if argv[0] == "purge":
            return remove(Layout(Path(root_arg) if test else default_root(), argv[1]), None, test)
    except (IndexError, ValueError):
        pass
    return FAILED


# ---------------------------------------------------------------- the runner (``--run-admin <id>``, elevated)
class _Out(io.StringIO):
    def write(self, s: str) -> int:
        if self.tell() < checkscript.MAX_OUT:
            super().write(s[:checkscript.MAX_OUT - self.tell()])
        return len(s)


def run_main(tid: int, root_arg: str = "") -> int:
    """One run of an approved admin part - started by its scheduled task, from the admin-only copy."""
    import runpy
    import traceback

    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        root = exe.parent.parent
        if exe.parent.name.lower() != "runner" or root != default_root().resolve():
            return 9                              # (only the copy in Program Files runs admin parts)
    elif root_arg:
        root = Path(root_arg).resolve()
    else:
        return 9
    d = Layout(root, user_sid()).task_dir(tid)
    started = time.time()
    out, err = _Out(), _Out()
    lock = threading.Lock()

    def finish(code: int, note: str = "", sha: str = "") -> None:
        with lock:
            data = {"start": started, "end": time.time(), "exit": code, "sha": sha, "out": out.getvalue()[-8000:],
                    "err": ((note + "\n") if note else "") + err.getvalue()[-4000:]}
            tmp = d / "last.json.new"
            try:
                tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, d / "last.json")
            except OSError:
                pass

    if not d.is_dir():
        return 8
    if off_marker(tid).exists():
        finish(0, "switched off by the user - not run")
        return 0
    try:
        approved = json.loads((d / "approved.json").read_text(encoding="utf-8"))
        source = (d / "admin.py").read_text(encoding="utf-8")
    except (OSError, ValueError):
        finish(3, "its approved script is missing")
        return 3
    sha = checkscript.sha(source)
    if sha != approved.get("sha"):
        finish(3, "its script was changed - not run (only the approved script runs)", sha)
        return 3
    work = d / "work"
    work.mkdir(exist_ok=True)
    sysdir = system_dir()
    for k in [k for k in os.environ if k.upper().startswith(("PYTHON", "PIXELCAT_", "_MEI", "_PYI"))]:
        os.environ.pop(k, None)
    os.environ.update(PATH=os.pathsep.join(str(p) for p in (sysdir, sysdir.parent, sysdir / "Wbem",
                                                              sysdir / "WindowsPowerShell" / "v1.0")),
                      PIXELCAT_ADMIN_DIR=str(work), PIXELCAT_ADMIN_STATE=str(d / "state.json"))
    os.chdir(work)

    def too_long() -> None:
        finish(124, f"it took longer than {TIMEOUT // 60} minutes - stopped", sha)
        os._exit(124)

    timer = threading.Timer(TIMEOUT, too_long)
    timer.daemon = True
    timer.start()
    code = 0
    real = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = out, err
    sys.argv = [str(d / "admin.py")]
    try:
        runpy.run_path(str(d / "admin.py"), run_name="__main__")
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    except BaseException:  # noqa: BLE001 - its error is its answer
        traceback.print_exc(file=err)
        code = 1
    finally:
        sys.stdout, sys.stderr = real
        timer.cancel()
    finish(code, "", sha)
    return code


# ---------------------------------------------------------------- the cat's side (never elevated)
class AdminParts:
    """Set up (one UAC prompt), run (no prompt) and remove (one prompt) admin parts.  ``root`` + ``test``: tests -
    a folder of their own, everything without admin rights and without Task Scheduler."""

    def __init__(self, root: Path | None = None, test: bool = False) -> None:
        self.root, self.test = root, test

    def layout(self) -> Layout:
        return Layout(self.root or default_root(), user_sid())

    def problem(self) -> str:
        """Why admin parts can't be set up here ('' = they can)."""
        if self.test:
            return ""
        if not getattr(sys, "frozen", False):
            return "admin parts need the installed Pixel Cat (the built exe), not Pixel Cat running from its source"
        from ..desktop import system

        if system.INSTANCE:
            return "test instances don't set up admin parts"
        if os.environ.get("PIXELCAT_NO_ADMIN"):
            return "admin rights are switched off here (PIXELCAT_NO_ADMIN)"
        return ""

    def _elevated_call(self, args: list[str], timeout: float = 600) -> int:
        from ..desktop import adminhelper as ah

        if self.test:
            args = [*args, "--admin-root", str(self.root)]
            proc = ah.launch_plain(args)
        else:
            try:
                proc = ah.launch_elevated(args)
            except ah.AdminError as exc:
                raise AdminPartError(str(exc)) from None
        try:
            if ah.k32.WaitForSingleObject(proc, int(timeout * 1000)) != 0:
                raise AdminPartError("the setup didn't finish in time")
            code = wintypes.DWORD()
            ctypes.windll.kernel32.GetExitCodeProcess(wintypes.HANDLE(proc), ctypes.byref(code))
            return int(code.value)
        finally:
            ah.k32.CloseHandle(proc)

    def install(self, tid: int, title: str, source: str, explain: str) -> None:
        """Windows' admin prompt (once): the approved script into C:\\Program Files\\PixelCat + its scheduled task."""
        why = self.problem()
        if why:
            raise AdminPartError(why)
        lay = self.layout()
        spec = checkscript.folder(tid) / "admin-request.json"
        spec.parent.mkdir(parents=True, exist_ok=True)
        spec.write_text(json.dumps({"title": title, "source": source, "explain": explain}, ensure_ascii=False),
                        encoding="utf-8")
        try:
            code = self._elevated_call(["--admin-part", "install", str(tid), checkscript.sha(source), lay.sid,
                                        str(spec)])
        finally:
            spec.unlink(missing_ok=True)
        if code != OK:
            raise AdminPartError(MESSAGES.get(code, f"the setup failed (exit code {code})"))
        off_marker(tid).unlink(missing_ok=True)

    def remove(self, tid: int) -> bool:
        """Switched off at once (a marker); removed for good after Windows' admin prompt - True if it's gone."""
        mark = off_marker(tid)
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text("off", encoding="utf-8")
        if not self.has(tid):
            return True
        try:
            gone = self._elevated_call(["--admin-part", "remove", str(tid), self.layout().sid]) == OK
        except AdminPartError as exc:
            log.info("admin part #%d stays (switched off): %s", tid, exc)
            return False
        return gone and not self.has(tid)

    def purge(self) -> bool:
        """All of this user's admin parts (uninstalling Pixel Cat)."""
        lay = self.layout()
        if not lay.user_dir.is_dir():
            return True
        try:
            return self._elevated_call(["--admin-part", "purge", lay.sid]) == OK
        except AdminPartError:
            return False

    def has(self, tid: int) -> bool:
        try:
            return (self.layout().task_dir(tid) / "approved.json").is_file()
        except (OSError, AdminPartError):
            return False

    def run(self, tid: int, want_sha: str, cancel: threading.Event | None = None) -> checkscript.Result:
        """Start the admin part (its scheduled task - no prompt) and wait for its answer."""
        from ..desktop import adminhelper as ah

        lay = self.layout()
        last = lay.task_dir(tid) / "last.json"
        if not (lay.task_dir(tid) / "approved.json").is_file():
            raise AdminPartError("its admin part isn't set up on this PC (any more)")
        t0 = time.time()
        if self.test:
            proc = ah.launch_plain(["--run-admin", str(tid), "--admin-root", str(lay.root)])
            ah.k32.CloseHandle(proc)
        else:
            r = _run([str(system_dir() / "schtasks.exe"), "/run", "/tn", lay.task_name(tid)])
            if r.returncode != 0:
                raise AdminPartError("Windows didn't start it (its scheduled task is gone?): "
                                     + r.stderr.decode("utf-8", "replace").strip()[-200:])
        end = t0 + TIMEOUT + 120
        data: dict = {}
        while time.time() < end:
            if cancel is not None and cancel.is_set():
                raise AdminPartError("stopped waiting for it (it may still be running)")
            try:
                data = json.loads(last.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            if data.get("start", 0) > t0 and data.get("end"):     # (a run that started after this request)
                break
            time.sleep(1.0)
        else:
            raise AdminPartError("it didn't answer in time")
        if data.get("sha") and data["sha"] != want_sha:
            raise AdminPartError("the admin part on this PC isn't the one you approved - it wasn't trusted")
        if data.get("exit"):
            tail = " | ".join(str(data.get("err") or "").strip().splitlines()[-4:])[-600:]
            raise AdminPartError(f"it failed (exit code {data['exit']}): {tail}")
        res = checkscript.parse(str(data.get("out") or ""))
        note = str(data.get("err") or "").strip()
        if note and not res.wake:
            res.wake = note[:300]
        return res
