"""The cat's agent inside its Windows VM:  PixelCat.exe --vm-agent C:\\CatLink

Started inside the cat's VirtualBox VM when it signs in (a scheduled task the setup made).  It answers the
cat through the link (link.py): it runs the chat's tools - with the VM's own mouse and keyboard, which are
nobody's but the cat's - downloads files, starts programs, installs apps (winget).

The user may step into the VM at any time (its window on the PC): the agent notices their mouse and
keyboard (input it didn't send itself) and waits until they've been idle for a few seconds - its
heartbeat says "user" meanwhile, and the cat tells them it's waiting.

Inside the VM (the VM's shared folders):
  C:\\PixelCat   the program (read-only)        C:\\CatLink    the link (mailbox)
  C:\\Cat        the chat's VM space: apps\\, browser\\, downloads\\, files\\, result\\ (finished work - the
                cat delivers it into the workspace)
  C:\\Workspace  the chat's workspace on the PC, read-only (work mode)

It only ever runs inside the cat's own VirtualBox VM (the token the cat gave that VM) - started anywhere
else it refuses, so it can never drive the user's own PC.  ``--vm-dry`` (tests): the screen and the hands
are fakes.
"""
from __future__ import annotations

import ctypes
import hashlib
import logging
import os
import subprocess
import threading
import time
import traceback
from ctypes import wintypes
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse

from .link import GuestLink

log = logging.getLogger(__name__)

SPACE = Path(r"C:\Cat")
WORKSPACE = Path(r"C:\Workspace")
FIREFOX_URL = "https://download.mozilla.org/?product=firefox-latest-ssl&os=win64&lang=en-US"
SEARCH = "https://www.bing.com/search?q={q}"
# what a test run fakes (they'd use the real mouse, keyboard and screen of the PC running the test)
DRY_FAKE = {"look_at_screen", "read_window", "click", "type_text", "replace_text", "press_keys", "scroll", "drag",
            "move_mouse", "zoom", "watch_screen", "wait", "open_app", "window_action", "close_app", "list_windows",
            "open_folder", "open_file", "open_settings", "take_screenshot", "open_url", "search_web"}
EXECUTABLE = {".exe", ".msi", ".msix", ".msixbundle", ".appx", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".jar", ".dll",
              ".scr", ".com", ".reg"}
MAX_DOWNLOAD = 4 * 2 ** 30


VBOX_CONTROL = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Oracle" / "VirtualBox Guest Additions" / \
    "VBoxControl.exe"


def in_cat_vbox(link: Path, tries: int = 30) -> bool:
    """Inside the cat's own VirtualBox VM: the token the cat gave THIS VM (a guest property only the VM can
    read) matches the one in the link folder.  Anywhere else - the user's PC, another VM - it doesn't."""
    if not VBOX_CONTROL.exists():
        return False
    for _ in range(tries):                               # (the cat sets it right after the VM starts)
        try:
            want = (link / "vbox-token").read_text(encoding="utf-8").strip()
            out = subprocess.run([str(VBOX_CONTROL), "--nologo", "guestproperty", "get", "/PixelCat/Token"],
                                 capture_output=True, text=True, timeout=20, creationflags=0x08000000).stdout
            got = out.split("Value:", 1)[1].strip() if "Value:" in out else ""
            if want and got == want:
                return True
        except (OSError, subprocess.SubprocessError):
            pass
        time.sleep(2.0)
    return False


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def _user_input_age() -> float | None:
    """Seconds since the user's own last input in this session (None: the last input was ours)."""
    from ..desktop import inputs

    info = LASTINPUTINFO(cbSize=ctypes.sizeof(LASTINPUTINFO))
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return None
    age = ((ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0
    at = time.monotonic() - age
    if inputs.last_own_input and at <= inputs.last_own_input + 0.6:
        return None
    return age


class GuestAgent:
    def __init__(self, link_dir: Path, dry: bool = False, space: Path = SPACE, workspace: Path = WORKSPACE) -> None:
        self.link = GuestLink(link_dir)
        self.dry = dry
        self.space = space
        self.workspace = workspace
        self.state, self.what = "ready", ""
        self.stop = threading.Event()
        self.cancel = threading.Event()
        self._busy_seq = ""
        for d in ("apps", "browser", "downloads", "files", "result"):
            (space / d).mkdir(parents=True, exist_ok=True)
        from ..llm.tools import AppHooks, ToolBox
        from ..settings import load_config

        self.toolbox = ToolBox(load_config(), AppHooks(
            lambda a: "There's no cat on the VM's desktop - this is my workbench.",
            lambda s, label: "Timers run on the PC, not in the VM.",
            lambda: "Use look_at_screen to see the VM.",
            self._clipboard, os.getpid()))
        self.toolbox.set_workspace(space)
        self.toolbox.extra_roots = [workspace]            # (read-only; its folder may come and go with the chat)
        self.toolbox.admin_check = lambda *_a: False       # (the VM's own rights - never an admin helper)
        self.agent = self.toolbox.agent
        self.agent.background = False              # (the VM's own mouse and keyboard - nobody else's)
        self.agent.cancel = self.cancel

    # ------------------------------------------------------------------ the loop
    def run(self) -> int:
        threading.Thread(target=self._beats, name="vm-beat", daemon=True).start()
        threading.Thread(target=self._frames, name="vm-frames", daemon=True).start()
        self.link.log(tool="start", did="The cat's agent started in the VM" + (" (test)" if self.dry else ""))
        work: threading.Thread | None = None
        queue: list[dict[str, Any]] = []
        while not self.stop.is_set():
            for req in self.link.requests():
                if req.get("cmd") == "cancel":
                    if req.get("args", {}).get("seq") == self._busy_seq:
                        self.cancel.set()
                    queue = [q for q in queue if q.get("seq") != req.get("args", {}).get("seq")]
                elif req.get("cmd") == "quit":
                    self.stop.set()
                else:
                    queue.append(req)
            if queue and (work is None or not work.is_alive()):
                req = queue.pop(0)
                work = threading.Thread(target=self._handle, args=(req,), name="vm-work", daemon=True)
                work.start()
            time.sleep(0.05)
        self.link.log(tool="stop", did="The cat's agent stopped")
        return 0

    def _beats(self) -> None:
        while not self.stop.is_set():
            try:
                self.link.beat(self.state, self.what, dry=self.dry)
            except OSError:
                pass
            time.sleep(1.0)

    def _user_busy(self) -> bool:
        if self.dry:
            return (self.link.folder / "dry_user").exists()
        idle = float(self.link.host().get("idle_s") or 4.0)
        age = _user_input_age()
        return age is not None and age < idle

    def _wait_for_user(self) -> None:
        """The user is using the VM: wait until they're done (STOP still works)."""
        if not self._user_busy():
            return
        log.info("vm agent: the user is using the VM - waiting")
        self.state = "user"
        while self._user_busy() and not self.cancel.is_set() and not self.stop.is_set():
            time.sleep(0.25)
        self.state = "busy"

    # ------------------------------------------------------------------ requests
    def _handle(self, req: dict[str, Any]) -> None:
        seq, cmd, args = str(req.get("seq")), str(req.get("cmd")), dict(req.get("args") or {})
        self._busy_seq = seq
        self.cancel.clear()
        self.state, self.what = "busy", cmd if cmd != "tool" else str(args.get("name"))
        try:
            if cmd == "hello":
                res: dict[str, Any] = {"ok": True, "dry": self.dry, "workspace": self.workspace.is_dir()}
            elif cmd == "tool":
                self._wait_for_user()
                res = self._tool(str(args.get("name")), dict(args.get("args") or {}))
            elif cmd == "download":
                res = self._download(str(args["url"]), str(args.get("name") or ""))
            elif cmd == "run":
                self._wait_for_user()
                res = self._run(str(args["path"]), [str(a) for a in args.get("args") or []],
                                float(args.get("wait") or 0))
            elif cmd == "install":
                res = self._install(str(args["package"]), str(args.get("source") or "winget"))
            elif cmd == "screen":
                res = {"image": self._screen_png()}
            else:
                res = {"error": f"unknown command {cmd}"}
        except Exception as exc:  # noqa: BLE001 - the cat gets the reason
            log.error("vm agent: %s failed: %s", cmd, traceback.format_exc())
            res = {"error": str(exc) or type(exc).__name__}
        if self.cancel.is_set():
            res.setdefault("cancelled", True)
        try:
            self.link.reply(seq, res)
        finally:
            self.state, self.what, self._busy_seq = "ready", "", ""

    def _tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        from ..llm.agent import AgentError, ToolOutput
        from ..llm.tools import ToolError

        see = args.pop("_see", True)
        if self.dry and name in DRY_FAKE:
            return self._dry_tool(name, args)
        if name in ("open_url", "search_web"):
            return self._open_web(name, args)
        try:
            spec, a = self.toolbox.prepare(name, args)
            a["_see"] = see
            out = self.toolbox.run(spec, a)
        except (ToolError, AgentError, OSError) as exc:
            self.link.log(tool=name, did=f"failed: {exc}"[:200])
            msg = str(exc)
            if name == "open_app":
                msg += (" - if it isn't installed in this VM: install it with vm_install (source winget) or use "
                        "another app that gives the same result - tell the user which (tell_user).")
            return {"error": msg}
        if isinstance(out, ToolOutput):
            res = {"text": out.text, "images": out.images, "display": out.display or out.text}
        else:
            res = {"text": str(out), "display": str(out)}
        self.link.log(tool=name, did=str(res["display"])[:200])
        return res

    def _dry_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        text = f"[test VM] {name} {args}"
        res: dict[str, Any] = {"text": text, "display": f"🖥 {name} (test VM)"}
        if name == "look_at_screen":
            res["images"] = [self._screen_png()]
        if name == "wait":
            time.sleep(min(5.0, float(args.get("seconds") or 1)))
        if name == "click":
            time.sleep(0.3)
            if (self.link.folder / "dry_user").exists():
                res["text"] += " (the user moved the mouse - stopped)"
        self.link.log(tool=name, did=res["display"])
        return res

    def _clipboard(self, text: str) -> str:
        from PySide6.QtGui import QGuiApplication

        QGuiApplication.clipboard().setText(text)
        return f"Copied {len(text)} characters to the VM's clipboard."

    # ------------------------------------------------------------------ the web, with logins per chat
    def _firefox(self) -> Path:
        """Firefox, installed into the VM space once (official Mozilla installer, its signature checked):
        its profile lives in the space, so each chat keeps its own logins (all chats share the Windows VM)."""
        from ..installer import signature_of

        exe = self.space / "apps" / "firefox" / "firefox.exe"
        if exe.exists():
            return exe
        setup = self.space / "downloads" / "firefox-setup.exe"
        if not setup.exists():
            self.link.log(tool="setup", did="Downloading Firefox from mozilla.org (once - it stays in this VM space)")
            self._fetch(FIREFOX_URL, setup)
        status, signer = signature_of(setup)
        if status != "Valid" or "Mozilla" not in signer:
            setup.unlink(missing_ok=True)
            raise RuntimeError(f"the Firefox installer's signature didn't check out ({status} {signer[:60]})")
        subprocess.run([str(setup), "/S", f"/InstallDirectoryPath={exe.parent}"], timeout=600)
        if not exe.exists():
            raise RuntimeError("Firefox didn't install")
        self.link.log(tool="setup", did="Firefox is ready in this VM space")
        return exe

    def _open_web(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "search_web":
            url = SEARCH.format(q=quote_plus(str(args.get("query") or "")))
        else:
            url = str(args.get("url") or "")
            if urlparse(url).scheme not in ("http", "https"):
                return {"error": "only http(s) addresses"}
        try:
            ff = self._firefox()
            (self.space / "browser").mkdir(exist_ok=True)
            subprocess.Popen([str(ff), "-profile", str(self.space / "browser"), "-no-remote", url], close_fds=True)
            where = "Firefox in the VM (logins made there stay in this VM space)"
        except Exception as exc:  # noqa: BLE001
            log.warning("vm agent: Firefox: %s", exc)
            os.startfile(url)  # type: ignore[attr-defined]
            where = f"the VM's Edge (Firefox couldn't be set up: {exc} - logins in Edge are shared by every chat)"
        time.sleep(3.0)
        self.link.log(tool=name, did=f"Opened {url}"[:200])
        text = f"Opened {url} in {where}. look_at_screen shows it."
        return {"text": text, "display": f"🖥 Opened {url[:80]} in the VM"}

    # ------------------------------------------------------------------ downloads and programs
    def _fetch(self, url: str, dest: Path) -> None:
        import requests

        tmp = dest.with_name(dest.name + ".part")
        done = 0
        with requests.get(url, stream=True, timeout=(15, 120), headers={"User-Agent": "Mozilla/5.0 PixelCat"}) as r:
            r.raise_for_status()
            with open(tmp, "wb") as fh:
                for chunk in r.iter_content(1 << 20):
                    if self.cancel.is_set():
                        raise RuntimeError("stopped")
                    done += len(chunk)
                    if done > MAX_DOWNLOAD:
                        raise RuntimeError("bigger than 4 GB - stopped")
                    fh.write(chunk)
        os.replace(tmp, dest)

    def _download(self, url: str, name: str) -> dict[str, Any]:
        from ..installer import signature_of

        name = Path(name or Path(urlparse(url).path).name or "download").name
        dest = self.space / "downloads" / name
        self.link.log(tool="download", did=f"Downloading {url}"[:200])
        self._fetch(url, dest)
        data_hash = hashlib.sha256()
        with open(dest, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                data_hash.update(chunk)
        res: dict[str, Any] = {"path": str(dest), "size": dest.stat().st_size, "sha256": data_hash.hexdigest()}
        if dest.suffix.lower() in EXECUTABLE:
            status, signer = ("dry", "") if self.dry else signature_of(dest)
            res.update(executable=True, signature=status, signer=signer)
        self.link.log(tool="download", did=f"Downloaded {name} ({res['size']:,} bytes)")
        return res

    def _install(self, package: str, source: str) -> dict[str, Any]:
        """An app from winget (Windows' package manager)."""
        import re

        if not re.match(r"^[A-Za-z0-9][\w.+\-]{0,120}$", package):
            return {"error": f"'{package}' isn't a package id"}
        if source != "winget":
            return {"error": "in this Windows VM the source is winget"}
        if self.dry:
            self.link.log(tool="install", did=f"(test) would install {package}")
            return {"ok": True, "output": "dry"}
        winget = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WindowsApps" / "winget.exe"
        if not winget.exists():
            return {"error": "there's no winget in this VM - use vm_download + vm_run, or another app that gives the "
                             "same result"}
        self.link.log(tool="install", did=f"Installing {package} (winget)")
        try:
            r = subprocess.run([str(winget), "install", "--id", package, "-e", "--silent", "--disable-interactivity",
                                "--accept-package-agreements", "--accept-source-agreements"], capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=1500, creationflags=0x08000000)
        except subprocess.TimeoutExpired:
            return {"error": f"installing {package} took longer than 25 minutes"}
        tail = (r.stdout or "")[-1500:] + (r.stderr or "")[-300:]
        self.link.log(tool="install", did=f"{'Installed' if r.returncode == 0 else 'Could not install'} {package}")
        return {"ok": True, "output": tail} if r.returncode == 0 else \
            {"error": f"installing {package} failed (exit {r.returncode}): {tail[-600:]}"}

    def _run(self, path: str, args: list[str], wait: float) -> dict[str, Any]:
        p = Path(path)
        if not p.is_file():
            return {"error": f"{p} doesn't exist in the VM"}
        if self.dry:
            self.link.log(tool="run", did=f"(test) would start {p.name} {' '.join(args)}")
            return {"started": True, "exit": 0 if wait else None, "dry": True}
        proc = subprocess.Popen([str(p), *args], cwd=str(p.parent), close_fds=True)
        self.link.log(tool="run", did=f"Started {p.name} {' '.join(args)}"[:200])
        if wait > 0:
            try:
                return {"started": True, "exit": proc.wait(timeout=wait)}
            except subprocess.TimeoutExpired:
                return {"started": True, "exit": None, "running": True}
        return {"started": True, "pid": proc.pid}

    # ------------------------------------------------------------------ the screen
    def _screen_image(self):  # type: ignore[no-untyped-def]
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QColor, QFont, QImage, QPainter

        if self.dry:
            img = QImage(960, 540, QImage.Format.Format_RGB32)
            img.fill(QColor(40, 90, 160))
            p = QPainter(img)
            p.setPen(QColor(255, 255, 255))
            p.setFont(QFont("Segoe UI", 28))
            p.drawText(img.rect(), Qt.AlignmentFlag.AlignCenter, f"Test VM\n{self.what or 'ready'}\n{time.strftime('%H:%M:%S')}")
            p.end()
            return img
        from ..desktop import capture, win32

        gm = win32.user32.GetSystemMetrics
        img = capture.grab((0, 0, gm(0), gm(1)))
        x, y = win32.cursor_pos()                     # (where the cat points: a red dot)
        p = QPainter(img)
        p.setBrush(QColor(230, 40, 60))
        p.setPen(QColor(255, 255, 255))
        p.drawEllipse(x - 7, y - 7, 14, 14)
        p.end()
        return img

    def _screen_png(self) -> str:
        from ..desktop import capture

        img, _s = capture.fit(self._screen_image(), 1600)
        return capture.to_base64_png(img)

    def _frames(self) -> None:
        from PySide6.QtCore import QBuffer, QIODevice, Qt

        while not self.stop.is_set():
            h = self.link.host()
            fps = max(0.2, min(5.0, float(h.get("fps") or 1.0)))
            if h.get("live"):
                try:
                    img = self._screen_image()
                    if img.width() > 960:
                        img = img.scaledToWidth(960, Qt.TransformationMode.SmoothTransformation)
                    buf = QBuffer()
                    buf.open(QIODevice.OpenModeFlag.WriteOnly)
                    img.save(buf, "JPG", 70)
                    self.link.put_frame(bytes(buf.data()))
                except Exception:  # noqa: BLE001 - a missed picture is no reason to stop
                    log.exception("vm agent: live picture failed")
            time.sleep(1.0 / fps)


def main(link_dir: str, dry: bool = False) -> int:
    """PixelCat.exe --vm-agent <link folder> [--vm-dry]"""
    link = Path(link_dir)
    if not dry and not in_cat_vbox(link):
        log.error("--vm-agent only runs inside the cat's own VirtualBox VM - refusing to drive this PC")
        if (link / "to_guest").is_dir():                 # (the cat's mailbox: it says why, so the user hears it)
            try:
                (link / "agent-refused.txt").write_text(
                    "it doesn't look like the cat's VM - the token the cat gave its VM isn't there "
                    f"(user account {os.environ.get('USERNAME', '?')!r})", encoding="utf-8")
            except OSError:
                pass
        return 2
    try:
        fh = logging.FileHandler(link / "agent-log.txt", encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logging.getLogger().addHandler(fh)
    except OSError:
        pass
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])          # (pictures need Qt)
    space = Path(os.environ.get("PIXELCAT_VM_SPACE") or SPACE)
    workspace = Path(os.environ.get("PIXELCAT_VM_WORKSPACE") or WORKSPACE)
    agent = GuestAgent(link, dry, space, workspace)
    log.info("vm agent started (link %s, space %s, dry %s)", link, space, dry)
    th = threading.Thread(target=agent.run, name="vm-agent", daemon=True)
    th.start()
    while th.is_alive():
        app.processEvents()
        time.sleep(0.05)
    return 0
