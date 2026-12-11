"""Check scripts: when no built-in check fits a long-term task, the AI writes a small Python script that
checks the thing ONCE and exits - the app runs it every few minutes, and the AI is only woken when the
script says so.  Waiting costs no tokens.

* The user approves it: the whole script is shown in the chat, and the task's approval card (always asked,
  also in auto mode) is the yes.  A script is never changed afterwards - a new one is a new task (asked
  again).  It's kept in the protected save; before each run its file is checked against the approved
  SHA-256 (a changed file doesn't run).
* It runs as its own process of Pixel Cat itself (``PixelCat.exe --run-check``: Python's standard library
  and ``requests``, no Python needed on the PC), with the user's normal rights - never admin -, below
  normal priority, without a window, at most ``TIMEOUT`` seconds, its output cut at ``MAX_OUT``.
* Its words to the app (stdout): ``WAKE: what happened`` wakes the AI with that; ``FILE: C:\\path`` hands a
  file to the user (a file card).  Anything else is just logged.  It remembers between runs in the JSON
  file named by ``PIXELCAT_CHECK_STATE``; its first run (``PIXELCAT_CHECK_FIRST=1``, right after the user's
  yes - it also shows the script works) only remembers how things are.
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .. import paths

log = logging.getLogger(__name__)

TIMEOUT = 120                      # seconds per run
MAX_OUT = 64 * 1024
MAX_SOURCE = 20_000                # characters
BELOW_NORMAL, NO_WINDOW = 0x00004000, 0x08000000
GUIDE = ("A check script (Python 3.12, standard library + requests) checks ONCE and exits - the app runs it every "
         "check_every minutes. It remembers between runs in the JSON file named by the environment variable "
         "PIXELCAT_CHECK_STATE (missing at first). PIXELCAT_CHECK_FIRST=1 on its first run: then only remember how "
         "things are, don't wake. Print 'WAKE: <what happened, with the details you need>' when the awaited thing "
         "happened (that wakes you), 'FILE: <full path>' for a file to hand to the user (e.g. something it "
         "downloaded - into PIXELCAT_DOWNLOADS or PIXELCAT_CHECK_DIR). No input(), no windows, at most 2 minutes, "
         "and never start programs. Exit code 0 = fine.")


class CheckError(Exception):
    """The script can't run, or failed - the message says why."""


@dataclass
class Result:
    wake: str = ""
    files: list[str] = field(default_factory=list)
    log: str = ""


def folder(tid: int) -> Path:
    return paths.data_dir() / "checks" / f"task-{tid}"


def sha(source: str) -> str:
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def check_source(source: str) -> str:
    """The script, tidied - or CheckError (too long, not Python)."""
    s = source.replace("\r\n", "\n").strip("\n") + "\n"
    if len(s) > MAX_SOURCE:
        raise CheckError(f"the script is too long ({len(s):,} characters, at most {MAX_SOURCE:,})")
    try:
        compile(s, "check.py", "exec")
    except SyntaxError as exc:
        raise CheckError(f"the script isn't valid Python: {exc.msg} (line {exc.lineno})") from None
    return s


def write(tid: int, source: str) -> Path:
    """The approved script as a file (written again from the save - a changed file never runs)."""
    d = folder(tid)
    d.mkdir(parents=True, exist_ok=True)
    p = d / "check.py"
    try:
        same = p.read_text(encoding="utf-8") == source
    except OSError:
        same = False
    if not same:
        p.write_text(source, encoding="utf-8")
    return p


def remove(tid: int) -> None:
    shutil.rmtree(folder(tid), ignore_errors=True)


def command(script: Path) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--run-check", str(script)]
    exe = Path(sys.executable)
    quiet = exe.with_name("pythonw.exe")
    return [str(quiet if quiet.is_file() else exe), str(Path(__file__).resolve().parents[2] / "main.py"),
            "--run-check", str(script)]


def run(script: Path, want_sha: str, first: bool = False, cancel: threading.Event | None = None) -> Result:
    """One run: what it says (WAKE / FILE lines) - or CheckError (changed file, failed, too slow)."""
    try:
        source = script.read_text(encoding="utf-8")
    except OSError:
        raise CheckError("its script file is gone") from None
    if sha(source) != want_sha:
        raise CheckError("its script file was changed - it doesn't run (only the approved script runs)")
    d = script.parent
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PIXELCAT_", "_MEI", "_PYI"))}
    env.update(PIXELCAT_CHECK_STATE=str(d / "state.json"), PIXELCAT_CHECK_DIR=str(d),
               PIXELCAT_CHECK_FIRST="1" if first else "0", PYTHONIOENCODING="utf-8", PYTHONUTF8="1",
               PIXELCAT_DOWNLOADS=str(paths.known_folder("downloads") or Path.home() / "Downloads"))
    for k in ("APPDATA", "LOCALAPPDATA"):                        # (tests move these - the script sees the same)
        if os.environ.get(k):
            env[k] = os.environ[k]
    proc = subprocess.Popen(command(script), cwd=str(d), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, creationflags=BELOW_NORMAL | NO_WINDOW, close_fds=True)
    out: dict[str, bytes] = {}

    def read(name: str, stream) -> None:  # type: ignore[no-untyped-def]
        out[name] = stream.read(MAX_OUT)
        stream.read()                                             # (the rest is dropped)

    readers = [threading.Thread(target=read, args=(n, s), daemon=True) for n, s in (("out", proc.stdout),
                                                                                   ("err", proc.stderr))]
    for r in readers:
        r.start()
    end = time.monotonic() + TIMEOUT
    while proc.poll() is None:
        if (cancel is not None and cancel.is_set()) or time.monotonic() > end:
            proc.kill()
            proc.wait(5)
            raise CheckError("stopped" if cancel is not None and cancel.is_set() else
                             f"it took longer than {TIMEOUT} s - stopped")
        time.sleep(0.2)
    for r in readers:
        r.join(5)
    text = out.get("out", b"").decode("utf-8", "replace")
    if proc.returncode != 0:
        err = out.get("err", b"").decode("utf-8", "replace").strip().splitlines()
        raise CheckError(f"it failed (exit code {proc.returncode}): " + " | ".join(err[-4:])[-600:])
    return parse(text)


def parse(text: str) -> Result:
    """A run's words to the app: WAKE: lines wake the AI, FILE: lines hand files to the user."""
    res = Result(log=text[-2000:])
    wakes = []
    for line in text.splitlines():
        s = line.strip()
        if s.upper().startswith("WAKE:"):
            wakes.append(s[5:].strip())
        elif s.upper().startswith("FILE:") and len(res.files) < 10:
            res.files.append(s[5:].strip().strip('"'))
    res.wake = " ".join(w for w in wakes if w)[:1500] or ("(it said WAKE)" if wakes else "")
    return res


# ---------------------------------------------------------------- what a script does (the app reads it itself)
_RUNS = {"subprocess.run", "subprocess.call", "subprocess.check_call", "subprocess.check_output", "subprocess.Popen",
         "subprocess.getoutput", "subprocess.getstatusoutput", "os.system", "os.startfile", "os.popen",
         "os.execv", "os.execl", "os.execvp", "os.spawnl", "os.spawnv", "os.spawnlp", "os.spawnvp"}
_NET = {"requests", "urllib", "http", "socket", "ftplib", "smtplib", "httpx", "aiohttp", "websocket", "ssl"}
_DELETES = {"rmtree", "remove", "unlink", "rmdir", "removedirs", "DeleteFile"}
_WRITES = {"write_text", "write_bytes", "copy", "copy2", "copyfile", "copytree", "move", "rename", "replace",
           "makedirs", "mkdir", "symlink", "link"}
_REG_CHANGE = {"SetValue", "SetValueEx", "DeleteKey", "DeleteKeyEx", "DeleteValue", "CreateKey", "CreateKeyEx"}
_DYNAMIC = {"eval", "exec", "compile", "__import__", "import_module", "run_path", "run_module", "loads"}


def _dotted(node: object) -> str:
    import ast

    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def facts(source: str) -> list[str]:
    """What a script can touch, read by the app itself (not the AI's words): programs it runs, the internet, files it
    deletes or writes, the registry, code built while it runs.  A quick look - not a guarantee."""
    import ast
    import re

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ["it isn't valid Python"]
    mods: set[str] = set()
    names: dict[str, str] = {}                      # (from x import y as z: z -> x.y)
    progs: list[str] = []
    runs = deletes = writes = reg_change = dynamic = False
    hosts: list[str] = []
    places: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                mods.add(a.name.split(".")[0])
                names[a.asname or a.name.split(".")[0]] = a.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module.split(".")[0])
            for a in node.names:
                names[a.asname or a.name] = f"{node.module}.{a.name}"
        elif isinstance(node, ast.Call):
            d = _dotted(node.func)
            head, _s, rest = d.partition(".")
            full = names.get(head, head) + ("." + rest if rest else "")
            last = d.rsplit(".", 1)[-1]
            if full in _RUNS or full.split(".")[-1] in ("startfile",) or (full.startswith("subprocess.")):
                runs = True
                if node.args:
                    a0 = node.args[0]
                    first = (a0.elts[0] if isinstance(a0, (ast.List, ast.Tuple)) and a0.elts else a0)
                    if isinstance(first, ast.Constant) and isinstance(first.value, str) and first.value.strip():
                        prog = first.value.strip().split()[0].strip('"') if not isinstance(a0, (ast.List, ast.Tuple)) \
                            else first.value
                        progs.append(Path(prog).name)
            if last in _DELETES and (full.startswith(("os.", "shutil.")) or "." in d):
                deletes = True
            if last in _WRITES and "." in d:
                writes = True
            if d == "open" and len(node.args) > 1 and isinstance(node.args[1], ast.Constant) and \
                    any(c in str(node.args[1].value) for c in "wax+"):
                writes = True
            if last in _REG_CHANGE:
                reg_change = True
            if last in _DYNAMIC and (d in ("eval", "exec", "compile", "__import__") or full.startswith(
                    ("importlib.", "runpy.", "pickle.", "marshal."))):
                dynamic = True
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            s = node.value
            hosts += re.findall(r"https?://([\w.-]+)", s)
            if re.match(r"^[A-Za-z]:[\\/]", s) or s.startswith("%") or s.startswith("\\\\"):
                places.append(s[:80])
    out = []
    if runs:
        uniq = list(dict.fromkeys(progs))
        out.append("runs programs: " + ", ".join(uniq[:8]) if uniq else
                   "runs programs (which ones is only decided while it runs)")
    if mods & _NET:
        uniq = list(dict.fromkeys(h.lower() for h in hosts))
        out.append("uses the internet" + (f": {', '.join(uniq[:6])}" if uniq else ""))
    if deletes:
        out.append("deletes files or folders")
    if writes:
        out.append("writes, copies or moves files")
    if "winreg" in mods:
        out.append("changes the registry" if reg_change else "reads the registry")
    if mods & {"ctypes", "cffi", "win32api", "win32con", "win32com", "pythoncom", "win32service"}:
        out.append("calls Windows directly (ctypes / pywin32) - what exactly is hard to see")
    if dynamic or mods & {"importlib", "runpy", "pickle", "marshal"}:
        out.append("builds and runs code while it runs - that part can't be checked here")
    if places:
        out.append("paths in it: " + ", ".join(list(dict.fromkeys(places))[:6]))
    return out or ["only reads and prints (no programs, internet, file changes or registry seen)"]


def _std_stream(which: int):  # type: ignore[no-untyped-def]
    """A text stream on the pipe the cat gave this process (windowed Python has no sys.stdout of its own)."""
    import ctypes
    import msvcrt

    h = ctypes.windll.kernel32.GetStdHandle(which)
    if not h or h == ctypes.c_void_p(-1).value:
        return None
    try:
        fd = msvcrt.open_osfhandle(h, os.O_WRONLY)
        return open(fd, "w", encoding="utf-8", errors="replace", buffering=1, closefd=False)
    except OSError:
        return None


def main(script: str) -> int:
    """``PixelCat.exe --run-check <file>``: the script, in this process (Python and requests come with it)."""
    import runpy
    import traceback

    for name, which in (("stdout", -11), ("stderr", -12)):
        if getattr(sys, name, None) is None:
            stream = _std_stream(which)
            if stream is not None:
                setattr(sys, name, stream)
    sys.argv = [script]
    sys.path.insert(0, str(Path(script).parent))
    try:
        runpy.run_path(script, run_name="__main__")
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    except BaseException:  # noqa: BLE001 - its error is its answer
        traceback.print_exc()
        return 1
    finally:
        for s in (sys.stdout, sys.stderr):
            try:
                if s is not None:
                    s.flush()
            except OSError:
                pass
    return 0
