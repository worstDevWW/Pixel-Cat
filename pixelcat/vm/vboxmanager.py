"""The cat's VM (VirtualBox): starting, waking, watching, repairing - and setting it up.

The VM KEEPS what's in it:
* Set up ONCE (``setup``): Ubuntu downloaded from ubuntu.com and installed by VirtualBox by itself in the
  background.  That VM becomes the MASTER COPY: a snapshot of it running, signed in.  Every chat (VM space)
  that needs the VM gets its OWN linked copy of it (``_make_clone``): made in seconds, no download, no setup,
  it starts right where the master copy was and only stores what changes in it.  Switching chats saves one
  copy and wakes the other.  Deleting a VM space deletes its copy (``forget_space``).
* A Windows VM (the user's own Windows ISO + their own key) is ONE installation - its license allows no
  copies: all chats share it, each with its own folders (swapped, no restart).
* "Close" saves the VM to disk (like a laptop's sleep) - the next start continues right where it was.
* No window: it runs headless.  The chat's live picture comes from VirtualBox; "Open window" attaches
  VirtualBox's own window (minimized, in the taskbar) - closing that window leaves the VM running.
* A Windows VM: the cat's agent runs inside (guest.py, through the link - link.py).  A Linux VM: no agent -
  the cat sees and acts through VirtualBox (vboxhands.py), the file tools work on the shared folders
  directly, and programs start inside through the Guest Additions (``vm_run``, ``vm_install``).
* While the user uses the VM (its window) the cat waits for them and says so.  When it stops answering the
  user is told at once and the cat repairs it (the agent, then the VM - twice); if it still doesn't work it's
  "broken": the user gets options (try again / a fresh VM space / work on the PC instead / turn the VM off).
* The VM account's password lives only in keys.dat (``vm:<name>``).

Worker threads only; ``notify(kind, text)`` must be thread-safe (the app posts it to the GUI thread).
"""
from __future__ import annotations

import ctypes
import hashlib
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import profiles, vbox
from .link import HostLink, LinkError
from .manager import SPACE_DIRS, STALE_S, Spaces, VmError, program_dir
from .vbox import VBoxError, VmInfo
from .vboxhands import GUI_ENV, Hands, guest_path

log = logging.getLogger(__name__)

FILE_TOOLS = {"read_file", "write_file", "edit_file", "list_files", "search_in_files", "make_folder", "move_file",
              "delete_file", "git"}
WRITE_TOOLS = {"write_file", "edit_file", "make_folder", "move_file", "delete_file"}
EXECUTABLE = {".exe", ".msi", ".msix", ".bat", ".cmd", ".ps1", ".vbs", ".jar", ".dll", ".scr", ".com", ".reg", ".deb",
              ".rpm", ".sh", ".run", ".bin", ".appimage", ".snap", ".py", ".pl"}
BOOT_TIMEOUT, BOOT_MAX = 300.0, 1200.0
AGENT_WAIT_S = 60.0                  # a repair: how long the agent restarted inside a Windows VM may take to answer
STUCK_S = 600.0                      # setup: the VM's screen unchanged this long (even its clock) = the installer froze
MAX_DOWNLOAD = 4 * 2 ** 30
PKG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._\-]{0,120}$")


class VBoxManager:
    settle_s = 8.0                       # after the setup: the desktop settles at its new size before the snapshot

    def __init__(self, cfg: Any, notify: Callable[[str, str], None], cli: Any = None, creds: Any = None,
                 reserved_gb: Callable[[], float] = lambda: 0.0, hw: Callable[[], Any] | None = None,
                 root: Path | None = None, console_factory: Callable[[str], Any] | None = None) -> None:
        self.cfg = cfg
        self.notify = notify
        self.reserved_gb = reserved_gb
        self._hw = hw
        self.root = root or vbox.vm_root(create=False)  # (made when the VM is first used)
        self.link = HostLink(self.root / "link")
        self.spaces = Spaces(self.root / "spaces")
        self.state = "off"                   # off | setup | starting | ready | recovering | broken | unavailable
        self.problem = ""                    # why it's broken / unavailable
        self.label = ""                      # what runs ("VirtualBox · Ubuntu 24.04 · 8 GB")
        self.space_id: str | None = None
        self.workspace: Path | None = None
        self.downloads: dict[str, dict[str, Any]] = {}   # VM path -> what's known about that download
        self.user_in_vm = False
        self._lock = threading.RLock()
        self._avail: tuple[float, Any] | None = None
        self._sup: threading.Thread | None = None
        self._sup_gen = 0
        self._stop_sup = threading.Event()
        self._window_shown = False           # its window shows (the user's choice / window view)
        self._boot_gen = 0                   # (a newer start or a stop ends the boot watcher)
        self.cli = cli or vbox.VBoxCli()
        self._creds = creds
        self._console_factory = console_factory or vbox.Console
        self.console: Any = None
        self.hands: Hands | None = None
        self.note = ""                       # while it's set up: what happens now
        self._frame: tuple[bytes, float] | None = None
        self._live_gen = 0
        self._fps = 1.5
        self._acts: list[dict[str, Any]] = []
        self._gui: subprocess.Popen[bytes] | None = None
        self._gui_hwnd = 0
        self._files: Any = None
        self._apt_fresh = False
        self._setup_cancel = threading.Event()
        self._user_closed = False
        self._run_id = ""                    # the VM in use: this chat's copy (Linux) or the master copy (Windows)
        self._fresh_copy = False             # (just made: a different size than the master copy's -> a fresh boot)
        self._info_lock = threading.RLock()
        self._live_want = False
        self._mounted: tuple[str | None, Path | None] | None = None

    # ------------------------------------------------------------------ what it is
    def info(self) -> VmInfo | None:
        return vbox.load_info(self.root)

    @property
    def vm_os(self) -> str:
        i = self.info()
        return i.os if i is not None else ""

    def _id(self) -> str:
        """The VM in use now: this chat's own copy (Linux) - else the master copy."""
        return self._run_id or self._base_id()

    def _base_id(self) -> str:
        i = self.info()
        return (i.uuid or i.name) if i is not None else vbox.vm_name()

    @property
    def per_chat(self) -> bool:
        """Every chat gets its own copy of the VM (Ubuntu is free to copy; a Windows license is for ONE
        installation - so a Windows VM is shared by all chats, each with its own folders)."""
        return self.vm_os == "linux"

    def clone_of(self, space_id: str | None) -> str:
        """This VM space's own copy ("" - none yet, or it was deleted in VirtualBox)."""
        i = self.info()
        c = (i.clones.get(space_id or "") if i is not None else None) or {}
        uuid = str(c.get("uuid") or "")
        return uuid if uuid and self.cli.exists(uuid) else ""

    def _make_clone(self, space_id: str) -> str:
        """A linked copy of the master copy for this chat's VM space: seconds, no download, no setup - it starts
        right where the master copy was (Ubuntu's desktop, signed in)."""
        with self._info_lock:
            have = self.clone_of(space_id)
            if have:
                return have
            info = self.info()
            if info is None or not info.ready:
                raise VmError("my VM isn't set up yet")
            base = info.uuid or info.name
            if vbox.BASE_SNAPSHOT not in self.cli.snapshots(base):
                raise VmError("my VM's master copy has no snapshot - set it up again (Settings -> Cat's VM)")
            name = f"{vbox.vm_name()} - {space_id}"
            stale = self.cli.info(name).get("UUID", "")
            if stale:                                       # (an unrecorded leftover - a cut-short earlier try)
                self.cli.run("controlvm", stale, "poweroff", timeout=60, check=False)
                self.cli.delete(stale)
            chats = self.root / "vbox" / "chats"
            left = chats / name
            if left.is_dir() and not self.cli.exists(name):  # (files of a copy that was never finished)
                shutil.rmtree(left, ignore_errors=True)
            t = time.monotonic()
            uuid = self.cli.clone(base, vbox.BASE_SNAPSHOT, name, chats)
            sp = self.spaces.get(space_id)
            try:
                self.cli.modify(uuid, "--description", f"Pixel Cat's VM for the chat '{sp.name if sp else space_id}' - "
                                                       f"a linked copy of {vbox.vm_name()}")
            except VBoxError:
                pass
            info = self.info() or info
            info.clones[space_id] = {"uuid": uuid, "name": name, "created": time.time()}
            vbox.save_info(self.root, info)
            log.info("vbox: copy %s for space %s made in %.1f s", uuid, space_id, time.monotonic() - t)
            return uuid

    def forget_space(self, space_id: str) -> None:
        """A VM space is deleted: its own copy of the VM goes too."""
        with self._info_lock:
            info = self.info()
            c = info.clones.pop(space_id, None) if info is not None else None
            if c is None:
                return
            uuid = str(c.get("uuid") or "")
            if uuid and uuid == self._run_id and self.running:
                info.clones[space_id] = c
                raise VmError("that chat's VM runs right now - close it first")
            if uuid and self.cli.exists(uuid):
                vbox.destroy(self.cli, uuid, inside=self.root / "vbox")
            vbox.save_info(self.root, info)

    # ------------------------------------------------------------------ what's possible
    def hardware(self) -> Any:
        if self._hw is not None:
            return self._hw()
        from ..desktop.hardware import detect

        return detect()

    def availability(self, fresh: bool = False) -> Any:
        if fresh or self._avail is None or time.monotonic() - self._avail[0] > 1800:
            self._avail = (time.monotonic(), vbox.check(self.cli, self.root))
        return self._avail[1]

    def cached_availability(self) -> Any:
        return self._avail[1] if self._avail is not None else None

    def settings_now(self) -> tuple[int, float, str]:
        """(memory MB, live pictures per second, what it is in words)."""
        mb, fps, _label = profiles.resolve(self.cfg.vm, self.hardware(), self.reserved_gb())
        mb = max(mb, profiles.MIN_MB)
        i = self.info()
        return mb, fps, f"VirtualBox · {i.os_label if i else 'VM'} · {mb // 1024} GB"

    @property
    def running(self) -> bool:
        return self.state in ("starting", "ready", "recovering")

    def cpus_now(self) -> int:
        return profiles.vbox_cpus(self.cfg.vm, self.hardware())

    def describe(self) -> str:
        """For the prompt: what the VM is."""
        i = self.info()
        if i is None:
            return ""
        if i.os == "windows":
            return f"you have your own VM ({i.os_label} in VirtualBox) for working in the background."
        return (f"you have your own VM ({i.os_label} in VirtualBox - a Linux desktop) for working in the background - "
                "this chat has its OWN copy of it (what you install or leave open in it stays for this chat).")

    def prompt_kind(self) -> str:
        return "vbox_windows" if self.vm_os == "windows" else "vbox_linux"

    def download_key(self, path: str) -> str:
        return guest_path(path).lower() if self.vm_os == "linux" else str(path).lower()

    def _creds_store(self) -> Any:
        if self._creds is None:
            from ..llm.external import Credentials

            self._creds = Credentials()
        return self._creds

    def _password(self, create: bool = False) -> str:
        key = "vm:" + vbox.vm_name()
        store = self._creds_store()
        pw = store.get(key)
        if not pw and create:
            pw = vbox.new_password()
            store.set(key, pw)
        if not pw:
            raise VmError("my VM's password is missing (keys.dat) - set the VM up again (Settings -> Cat's VM)")
        return str(pw)

    # ------------------------------------------------------------------ starting
    def ensure(self, space_id: str, workspace: Path | None, cancel: threading.Event | None = None) -> None:
        with self._lock:
            if self.state == "broken":
                raise VmError(f"my VM is broken ({self.problem}) - the user decides what happens next")
            if self.state == "setup":
                raise VmError(f"my VM is still being set up ({self.note or 'in the background'}) - I work on the "
                              "user's PC meanwhile")
            same = self.space_id == space_id and self.workspace == workspace
            if self.state == "ready":
                if not self._alive():
                    self.state = "off"
                elif same:
                    return
                elif self.per_chat and self.space_id != space_id:
                    self.notify("switch", "🖥 Switching to this chat's own VM - the other chat's VM is saved and "
                                          "continues later right where it was.")
                    self._stop_vm(save=True)
                else:
                    try:
                        self.space_id, self.workspace = space_id, workspace
                        self._mount()
                        self.spaces.touch(space_id)
                        sp = self.spaces.get(space_id)
                        self.notify("switch", f"🖥 My VM now uses this chat's VM space ('{sp.name if sp else '?'}') - no "
                                              "restart needed.")
                        return
                    except (VBoxError, OSError) as exc:
                        log.warning("vbox: swapping folders: %s", exc)
                        self.state = "off"
            if self.state == "starting":
                if not same and self.per_chat and self.space_id != space_id:
                    raise VmError("my VM is still starting for another chat - try again in a moment")
                if not same:
                    self.space_id, self.workspace = space_id, workspace    # (the boot mounts these)
            else:
                self._launch(space_id, workspace)
        self._wait_up(cancel)

    def _start(self, space_id: str, workspace: Path | None, cancel: threading.Event | None, quiet: bool = False) -> None:
        self._launch(space_id, workspace, quiet)
        self._wait_up(cancel)

    def _wait_up(self, cancel: threading.Event | None) -> None:
        """Until it's up (the boot watcher decides) - STOP leaves the VM starting."""
        while self.state == "starting":
            if cancel is not None and cancel.is_set():
                raise VmError("stopped - my VM goes on starting in the background (it's there for the next step)")
            time.sleep(0.25)
        if self.state != "ready":
            raise VmError(self.problem or "my VM didn't start")

    def _boot_failed(self, quiet: bool, why: str) -> None:
        self.state, self.problem = "broken", why
        log.warning("vbox: start failed: %s", why)
        if not quiet:                                    # (a repair tells the user itself)
            self.notify("broken", f"😿 My VM didn't start: {why}")

    def _alive(self) -> bool:
        try:
            st = self.cli.state(self._id())
        except (VBoxError, OSError, subprocess.SubprocessError):
            return False
        if st != "running":
            return False
        if self.vm_os == "windows":
            b = self.link.beat()
            return b is not None and b.get("age", 99) < STALE_S
        return True

    def _launch(self, space_id: str, workspace: Path | None, quiet: bool = False) -> None:
        avail = self.availability(fresh=True)
        if not avail.ready:
            self.state, self.problem = "unavailable", avail.problem()
            raise VmError(self.problem)
        windows = self.vm_os == "windows"
        if windows and program_dir() is None:
            raise VmError("my VM agent isn't built yet (run build.py) - working on the PC instead")
        space = self.spaces.get(space_id)
        if space is None:
            raise VmError("that VM space is gone")
        for sub in SPACE_DIRS:
            (self.spaces.folder(space.id) / sub).mkdir(parents=True, exist_ok=True)
        mem, fps, label = self.settings_now()
        self._fps = fps
        if windows:
            self.link.folder.mkdir(parents=True, exist_ok=True)
            self.link.reset()
            self.link.settings(live=False, fps=fps, idle_s=4.0)
        self._run_id = self.clone_of(space.id) if self.per_chat else self._base_id()
        st = self.cli.state(self._run_id) if self._run_id else ""
        self.state, self.problem, self.label = "starting", "", label
        self.space_id, self.workspace = space.id, workspace
        self.spaces.touch(space.id)
        self._user_closed = False
        if not quiet:
            if self.per_chat and not self._run_id:
                text = ("Making this chat its own copy of my VM - ready in seconds (no download, no setup) - in the "
                        "background, no window…")
            elif st == "saved":
                text = "Waking my VM up (it continues where it was) - in the background, no window…"
            else:
                text = f"Starting my VM ({label}) - in the background, no window - about a minute…"
            self.notify("starting", text)
        log.info("vbox: starting (%s, %s, %s, space %s, workspace %s)", label, self._run_id or "new copy", st, space.id,
                 workspace)
        self._boot_gen += 1
        threading.Thread(target=self._boot, args=(self._boot_gen, quiet), name="vbox-boot", daemon=True).start()

    def _size_differs(self, vid: str) -> bool:
        """The memory or cores the user wants now aren't the ones this VM was saved with."""
        info = self.cli.info(vid)
        mem, _fps, _label = self.settings_now()
        try:
            return int(info.get("memory") or mem) != mem or int(info.get("cpus") or self.cpus_now()) != self.cpus_now()
        except ValueError:
            return False

    def _apply_settings(self, vid: str) -> None:
        """Memory, cores, network, clipboard, sound - VirtualBox takes them only while the VM is off."""
        mem, _fps, _label = self.settings_now()
        v = self.cfg.vm
        args = ["--memory", str(mem), "--cpus", str(self.cpus_now()), "--nic1", "nat" if v.network else "none",
                "--clipboard-mode", "bidirectional" if v.clipboard else "disabled"]
        if v.network:
            args += vbox.NAT_DNS
        args += (["--audio-enabled", "on", "--audio-in", "on", "--audio-out", "on"] if v.microphone
                 else ["--audio-enabled", "off"])
        self.cli.modify(vid, *args)

    def _boot(self, gen: int, quiet: bool) -> None:
        windows = self.vm_os == "windows"
        try:
            if self.per_chat and not self._run_id:
                self._run_id = self._make_clone(str(self.space_id))
                self._fresh_copy = True
            vid = self._id()
            st = self.cli.state(vid)
            if not st:
                raise VmError("my VirtualBox VM is gone (deleted in VirtualBox?) - set it up again")
            if st == "saved" and self._fresh_copy and self._size_differs(vid):
                self.cli.discard_state(vid)              # (a new size: this copy boots fresh with it, once)
                st = "poweroff"
            self._fresh_copy = False
            if st in ("poweroff", "aborted"):
                self._apply_settings(vid)
            if st == "paused":
                self.cli.resume(vid)
            elif st != "running":
                self.cli.start(vid)
            self._new_console()
            self._mount()
            if windows:
                token = secrets.token_hex(16)
                (self.link.folder / "vbox-token").write_text(token, encoding="utf-8")
                self.cli.set_prop(vid, "/PixelCat/Token", token)
        except (VBoxError, VmError, OSError, subprocess.SubprocessError) as exc:
            if gen == self._boot_gen:
                self._boot_failed(quiet, f"VirtualBox didn't start it: {exc}")
            return
        start = time.monotonic()
        deadline = start + BOOT_TIMEOUT
        refused = self.link.folder / "agent-refused.txt"
        while gen == self._boot_gen and self.state == "starting":
            if self._up(windows):
                if not windows:
                    try:
                        self.console.video_hint(*vbox.SCREEN)
                    except (VBoxError, OSError):
                        pass
                if self._mounted != (self.space_id, self.workspace):
                    try:                                  # (another chat's folders were asked for meanwhile)
                        self._mount()
                    except (VBoxError, OSError) as exc:
                        self._boot_failed(quiet, f"VirtualBox didn't share the chat's folders: {exc}")
                        return
                self.apply_view()
                self.state = "ready"
                self._watch()
                if not quiet:
                    self.notify("ready", "🖥 My VM is ready - it works in the background." + (
                        " Watch it live in the chat, or open its window (Open window)." if self.cfg.vm.view == "chat"
                        else " Its window waits minimized in your taskbar - open it to watch or step in any time, "
                             "I'll wait while you use it."))
                return
            if windows and refused.exists():               # (the agent found itself outside the cat's VM)
                why = refused.read_text(encoding="utf-8", errors="replace").strip()[:200]
                self._boot_failed(quiet, f"my agent refused to run in it ({why})")
                return
            try:
                st = self.cli.state(vid)
            except (VBoxError, OSError, subprocess.SubprocessError):
                st = ""
            if st in ("poweroff", "aborted", "gurumeditation", ""):
                self._boot_failed(quiet, f"the VM stopped while starting ({st or 'gone'})")
                return
            now = time.monotonic()
            if st == "running" and now < start + BOOT_MAX and now > deadline - 5 and self._booting():
                deadline = now + 60                       # (it visibly works: wait on)
            if now > deadline:
                self._boot_failed(quiet, "the VM runs, but " + ("my agent inside didn't start" if windows else
                                                                 "its desktop didn't come up") +
                                  " - open its window to see what's on its screen")
                return
            time.sleep(1.0)

    def _booting(self) -> bool:
        """The VM is still busy coming up (its screen keeps changing)."""
        try:
            a = self.console.screenshot()[0]
            time.sleep(1.5)
            b = self.console.screenshot()[0]
            return a != b
        except (VBoxError, OSError, AttributeError):
            return False

    def _up(self, windows: bool) -> bool:
        if windows:
            b = self.link.beat()
            return b is not None and b.get("age", 99) < STALE_S
        try:
            return self.console is not None and self.console.desktop_up(vbox.USER)
        except (VBoxError, OSError):
            return False

    def _new_console(self) -> None:
        if self.console is not None:
            self.console.close()
        self.console = self._console_factory(self._id())
        self.hands = Hands(self.console, self._gui_run, self._act) if self.vm_os == "linux" else None
        if self._live_want:                               # (the chat already asked for the live picture)
            self.live(True)

    def _mount(self) -> None:
        """The chat's VM space (and workspace, read-only) - for a Windows VM also the program and the link."""
        vid = self._id()
        self._mounted = (self.space_id, self.workspace)
        linux = self.vm_os == "linux"
        space = self.spaces.folder(self.space_id) if self.space_id else self.root / "setup-space"
        space.mkdir(parents=True, exist_ok=True)
        ws = self.workspace if self.workspace is not None and self.workspace.is_dir() else None
        want: list[tuple[str, Path | None, bool, str | None]] = [
            (vbox.SHARE_SPACE, space, False, vbox.LINUX_SPACE if linux else None),
            (vbox.SHARE_WORKSPACE, ws, True, vbox.LINUX_WORKSPACE if linux else None)]
        if not linux:
            want += [(vbox.SHARE_PROGRAM, program_dir(), True, None), (vbox.SHARE_LINK, self.link.folder, False, None)]
        for name, path, ro, mount in want:
            if path is not None:
                vbox.check_share(path)
        for name, path, ro, mount in want:
            self.cli.unshare(vid, name)
            if path is not None:
                self.cli.share(vid, name, path, ro, mount)

    # ------------------------------------------------------------------ using it
    def call(self, cmd: str, args: dict[str, Any], timeout: float = 120.0,
             cancel: threading.Event | None = None) -> dict[str, Any]:
        if self.state != "ready":
            raise VmError({"recovering": "my VM is being repaired right now - try again in a minute",
                           "broken": f"my VM is broken ({self.problem})", "setup": "my VM is still being set up",
                           "starting": "my VM is still starting"}.get(self.state, "my VM isn't running"))
        if self.vm_os == "windows":
            try:
                return self.link.call(cmd, args, timeout, STALE_S, cancel, self._waiting)
            except LinkError as exc:
                if exc.gone:
                    threading.Thread(target=self.recover, name="vm-recover", daemon=True).start()
                    raise VmError("my VM stopped answering - I'm repairing it now; do that step again once it's back "
                                  "(the user is told)") from None
                raise VmError(str(exc)) from None
            finally:
                if self.user_in_vm:
                    self._waiting("ready")
        try:
            return self._linux(cmd, args, cancel)
        except VBoxError as exc:
            if not self._alive():
                threading.Thread(target=self.recover, name="vm-recover", daemon=True).start()
                raise VmError("my VM stopped answering - I'm repairing it now; do that step again once it's back "
                              "(the user is told)") from None
            return {"error": str(exc)}
        finally:
            if self.user_in_vm:
                self._waiting("ready")

    def _waiting(self, state: str) -> None:
        if state == "user" and not self.user_in_vm:
            self.user_in_vm = True
            self.notify("user", "🖐 You're using my VM - I'll wait until you're done (a few seconds without "
                                "mouse or keyboard there), then go on.")
        elif state != "user" and self.user_in_vm:
            self.user_in_vm = False
            self.notify("user_done", "Thanks - going on in the VM.")

    def tool(self, name: str, args: dict[str, Any], timeout: float = 120.0,
             cancel: threading.Event | None = None) -> dict[str, Any]:
        return self.call("tool", {"name": name, "args": args}, timeout, cancel)

    def result_dir(self) -> Path | None:
        return self.spaces.folder(self.space_id) / "result" if self.space_id else None

    def _linux(self, cmd: str, args: dict[str, Any], cancel: threading.Event | None) -> dict[str, Any]:
        if cmd == "tool":
            name, a = str(args.get("name")), dict(args.get("args") or {})
            if name in FILE_TOOLS:
                return self._file_tool(name, a)
            self._wait_user(cancel)
            assert self.hands is not None
            return self.hands.tool(name, a, cancel)
        if cmd == "download":
            return self._download(str(args["url"]), str(args.get("name") or ""), cancel)
        if cmd == "run":
            self._wait_user(cancel)
            return self._run_program(str(args["path"]), [str(x) for x in args.get("args") or []],
                                     float(args.get("wait") or 0), cancel)
        if cmd == "install":
            return self._install(str(args["package"]), str(args.get("source") or "apt"), cancel)
        if cmd == "screen":
            assert self.hands is not None
            return {"image": self.hands.picture()["images"][0]}
        return {"error": f"unknown command {cmd}"}

    # the user stepping in (Linux: the VM's window has their keyboard and mouse) -------------------------
    def _user_active(self) -> bool:
        h = self.window()
        if not h or not self._window_shown:
            return False
        if int(ctypes.windll.user32.GetForegroundWindow() or 0) != h:
            return False
        from ..desktop import win32

        return win32.idle_seconds() < 4.0

    def _wait_user(self, cancel: threading.Event | None) -> None:
        while self._user_active():
            if not self.user_in_vm:
                self._waiting("user")
            if cancel is not None and cancel.is_set():
                return
            time.sleep(0.25)

    # files: on the shared folders, from the PC ---------------------------------------------------------
    def _host_path(self, text: str, write: bool) -> Path:
        from ..llm.tools import ToolError

        t = str(text or "").strip().strip("\"'")
        space = self.spaces.folder(self.space_id) if self.space_id else None
        m = re.match(r"^(?:[\\/]*c:[\\/]+|~[\\/]+|/home/cat/+)(cat|workspace)(?:[\\/]+(.*))?$", t, re.I)
        if m:
            which, rest = m.group(1).lower(), m.group(2) or ""
        elif re.match(r"^[a-zA-Z]:|^\\\\|^/|^~", t):
            raise ToolError(f"{t} isn't in my VM (C:\\Cat... = /home/cat/Cat, C:\\Workspace... = /home/cat/Workspace)")
        else:
            which, rest = "cat", t
        base = space if which == "cat" else self.workspace
        if base is None:
            raise ToolError("this chat has no workspace in my VM" if which == "workspace" else "no VM space yet")
        base = base.resolve()
        p = (base / rest.replace("\\", "/")).resolve() if rest and rest != "." else base
        if p != base and base not in p.parents:
            raise ToolError("that's outside my VM's folders")
        if write and which == "workspace":
            raise ToolError("C:\\Workspace is read-only in my VM - put results into C:\\Cat\\result and vm_deliver them")
        return p

    def _vm_paths(self, text: str) -> str:
        """Paths on the PC back to the VM's names (C:\\Cat, C:\\Workspace) - the AI knows those."""
        out = str(text)
        for base, name in ((self.spaces.folder(self.space_id) if self.space_id else None, "C:\\Cat"),
                           (self.workspace, "C:\\Workspace")):
            if base is not None:
                out = re.sub(re.escape(str(base.resolve())), lambda _m, n=name: n, out, flags=re.I)
        return out

    def _file_box(self) -> Any:
        from ..llm.tools import AppHooks, ToolBox

        if self._files is None:
            self._files = ToolBox(self.cfg, AppHooks(lambda a: "", lambda s, label: "", lambda: "",
                                                     lambda t: "", os.getpid()))
            self._files.admin_check = lambda *_a: False   # (the VM's files never use the PC's admin rights)
        self._files.set_workspace(self.spaces.folder(self.space_id) if self.space_id else None)
        self._files.extra_roots = [self.workspace.resolve()] if self.workspace is not None else []
        return self._files

    def _file_tool(self, name: str, a: dict[str, Any]) -> dict[str, Any]:
        from ..llm.agent import AgentError, ToolOutput
        from ..llm.tools import ToolError

        if name == "git":
            return {"error": "in my Linux VM, run git inside it: vm_run path=/usr/bin/git args=['-C', "
                             "'/home/cat/Cat/<folder>', 'status'] (vm_install git first if it's missing)."}
        a = {k: v for k, v in a.items() if k != "_see"}
        try:
            for k in ("path", "folder", "to"):
                if a.get(k):
                    a[k] = str(self._host_path(str(a[k]), name in WRITE_TOOLS))
            box = self._file_box()
            spec, prepared = box.prepare(name, a)
            out = box.run(spec, prepared)
        except (ToolError, AgentError, OSError) as exc:
            return {"error": self._vm_paths(str(exc))}
        text = self._vm_paths(out.text if isinstance(out, ToolOutput) else str(out))
        self._act(name, text[:200])
        return {"text": text, "display": "🖥 " + text.split("\n", 1)[0][:120]}

    # downloads, programs and installs ----------------------------------------------------------------
    def _download(self, url: str, name: str, cancel: threading.Event | None) -> dict[str, Any]:
        import requests
        from urllib.parse import urlparse

        if not self.space_id:
            return {"error": "no VM space yet"}
        name = Path(name or Path(urlparse(url).path).name or "download").name
        dest = self.spaces.folder(self.space_id) / "downloads" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        self._act("download", f"Downloading {url}"[:200])
        tmp = dest.with_name(dest.name + ".part")
        h = hashlib.sha256()
        done = 0
        with requests.get(url, stream=True, timeout=(15, 120), headers={"User-Agent": "Mozilla/5.0 PixelCat"}) as r:
            r.raise_for_status()
            with open(tmp, "wb") as fh:
                for chunk in r.iter_content(1 << 20):
                    if cancel is not None and cancel.is_set():
                        tmp.unlink(missing_ok=True)
                        return {"error": "stopped", "cancelled": True}
                    done += len(chunk)
                    if done > MAX_DOWNLOAD:
                        tmp.unlink(missing_ok=True)
                        return {"error": "bigger than 4 GB - stopped"}
                    h.update(chunk)
                    fh.write(chunk)
        os.replace(tmp, dest)
        with open(dest, "rb") as fh:
            head = fh.read(4)
        executable = dest.suffix.lower() in EXECUTABLE or head == b"\x7fELF" or head[:2] == b"MZ" or head[:2] == b"#!"
        guest = f"{vbox.LINUX_SPACE}/downloads/{name}"
        self._act("download", f"Downloaded {name} ({done:,} bytes)")
        res: dict[str, Any] = {"path": guest, "size": done, "sha256": h.hexdigest()}
        if executable:
            res.update(executable=True, signature="none (Linux programs carry no Windows signature)", signer="")
        return res

    def _gui_run(self, exe: str, args: list[str], wait_s: float, cancel: threading.Event | None = None) -> dict[str, Any]:
        """A program inside the Linux VM, with its desktop's environment (for windows to show)."""
        try:
            return self.console.run(vbox.USER, self._password(), exe, args, GUI_ENV, wait_s, cancel=cancel)
        except (VBoxError, VmError) as exc:
            return {"error": str(exc)}

    def _run_program(self, path: str, args: list[str], wait: float,
                     cancel: threading.Event | None = None) -> dict[str, Any]:
        exe = guest_path(path) if not path.startswith("/") else path
        if wait <= 0:
            res = self._gui_run("/usr/bin/setsid", ["-f", exe, *args], 0.0)
        else:
            res = self._gui_run(exe, args, wait, cancel)
        if not res.get("error"):
            self._act("run", f"Ran {exe} {' '.join(args)}"[:200])
        return res

    def _install(self, package: str, source: str, cancel: threading.Event | None = None) -> dict[str, Any]:
        if not PKG_RE.match(package):
            return {"error": f"'{package}' isn't a package name"}
        if source == "snap":
            cmd = f"sudo -n snap install {package}"
        elif source == "apt":
            update = "" if self._apt_fresh else "sudo -n apt-get update -q && "
            cmd = (f"{update}sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y -q {package}")
        else:
            return {"error": "in my Linux VM: source apt (Ubuntu's software) or snap"}
        self._act("install", f"Installing {package} ({source})")
        res = self._gui_run("/usr/bin/bash", ["-c", cmd + " 2>&1"], 1500.0, cancel)
        if res.get("cancelled"):
            self._act("install", f"Stopped installing {package}")
            return res
        if res.get("error"):
            return res
        ok = res.get("exit") == 0
        if ok and source == "apt":
            self._apt_fresh = True
        if self.hands is not None:
            self.hands._apps = None
        self._act("install", f"{'Installed' if ok else 'Could not install'} {package}")
        tail = str(res.get("output") or "")[-1500:]
        if res.get("running"):
            return {"ok": False, "error": f"installing {package} is still running after 25 minutes", "output": tail}
        return {"ok": ok, "output": tail} if ok else {"error": f"installing {package} failed (exit "
                                                                f"{res.get('exit')}): {tail[-600:]}"}

    # ------------------------------------------------------------------ the live picture
    def live(self, on: bool) -> None:
        """The live picture (also while it's set up) - wanted now and then: it starts once there's a console."""
        self._live_want = bool(on)
        self._live_gen += 1
        if on and self.console is not None and self.state in ("ready", "setup", "starting"):
            threading.Thread(target=self._frames, args=(self._live_gen,), name="vbox-frames", daemon=True).start()

    def _frames(self, gen: int) -> None:
        from PySide6.QtCore import QBuffer, QIODevice, Qt
        from PySide6.QtGui import QImage

        while gen == self._live_gen and self.state in ("ready", "setup", "starting"):
            try:
                png, _w, _h = self.console.screenshot()
                img = QImage.fromData(png, "PNG")
                if img.width() > 960:
                    img = img.scaledToWidth(960, Qt.TransformationMode.SmoothTransformation)
                buf = QBuffer()
                buf.open(QIODevice.OpenModeFlag.WriteOnly)
                img.save(buf, "JPG", 70)
                self._frame = (bytes(buf.data()), time.time())
            except (VBoxError, OSError, AttributeError):
                pass
            time.sleep(1.0 / max(0.2, min(5.0, self._fps)))

    def frame(self) -> tuple[bytes, float] | None:
        return self._frame if self.state in ("ready", "setup", "starting") else None

    def screen_png(self) -> bytes:
        """(A worker thread.)  The VM's screen as VirtualBox shows it (PNG, without the cat's pointer)."""
        if self.state != "ready" or self.console is None:
            raise VmError("my VM isn't running")
        return self.console.screenshot()[0]

    def activity(self, n: int = 30) -> list[dict[str, Any]]:
        """What was done in the VM lately - a Linux VM: in THIS chat's copy."""
        if self.vm_os == "windows":
            return self.link.activity(n)
        return [a for a in self._acts if a.get("space") == self.space_id][-n:]

    def _act(self, tool: str, did: str) -> None:
        self._acts.append({"t": time.strftime("%H:%M:%S"), "tool": tool, "did": did, "space": self.space_id})
        del self._acts[:-500]

    # ------------------------------------------------------------------ watching and repairing
    def _watch(self) -> None:
        """A fresh watcher (an older one ends by itself)."""
        self._sup_gen += 1
        self._stop_sup.clear()
        self._sup = threading.Thread(target=self._supervise, args=(self._sup_gen,), name="vm-watch", daemon=True)
        self._sup.start()

    def _supervise(self, gen: int) -> None:
        while not self._stop_sup.wait(2.0) and gen == self._sup_gen:
            if self.state != "ready":
                continue
            if self._gui is not None and self._gui.poll() is not None:
                self._gui, self._gui_hwnd, self._window_shown = None, 0, False
                self.notify("view", "")
            try:
                st = self.cli.state(self._id())
            except (VBoxError, OSError, subprocess.SubprocessError):
                continue
            if st in ("poweroff", "saved") and self._user_closed_it():
                return
            if st != "running" or (self.vm_os == "windows" and not self._alive()):
                self.recover()
                return

    def _user_closed_it(self) -> bool:
        """The user closed the VM in its own window (power off / save): that's their call - no repair."""
        if not self._user_closed:
            return False
        self.state = "off"
        self.notify("stopped", "🖥 You closed my VM - it starts again the next time I need it.")
        return True

    def recover(self) -> bool:
        with self._lock:
            if self.state != "ready":
                return self.state == "ready"
            self.state = "recovering"
            log.warning("vbox: stopped answering - repairing")
            self.notify("recovering", "🛠 My VM stopped answering - I'm trying to get it back (your VM space with its "
                                      "files is safe, and so is everything in the VM).")
            vid, space, ws = self._id(), self.space_id, self.workspace
            if self.vm_os == "windows" and self.cli.state(vid) == "running":
                try:
                    self.console.run(vbox.USER, self._password(), r"C:\Windows\System32\schtasks.exe",
                                     ["/Run", "/TN", "PixelCatAgent"], None, 30.0)
                    end = time.monotonic() + AGENT_WAIT_S
                    while time.monotonic() < end:
                        b = self.link.beat()
                        if b is not None and b.get("age", 99) < STALE_S:
                            self.state = "ready"
                            self._watch()
                            self.notify("recovered", "🖥 My VM is back (I restarted my agent in it).")
                            return True
                        time.sleep(0.5)
                except (VBoxError, VmError, AttributeError) as exc:
                    log.warning("vbox: agent restart: %s", exc)
            why = ""
            for attempt in (1, 2):
                try:
                    st = self.cli.state(vid)
                    if attempt == 1 and st == "running":
                        self.cli.reset(vid)
                    elif st in ("running", "paused", "gurumeditation", "stuck"):
                        self.cli.poweroff(vid)
                        time.sleep(2)
                    assert space is not None
                    self._start(space, ws, None, quiet=True)
                    self.notify("recovered", f"🖥 My VM is back (restarted{' twice' if attempt == 2 else ''}).")
                    return True
                except (VmError, VBoxError, AssertionError, OSError) as exc:
                    why = str(exc)
                    log.warning("vbox: restart %d failed: %s", attempt, why)
            self.state, self.problem = "broken", why or "it doesn't start any more"
            self.notify("broken", f"😿 My VM doesn't work any more: {self.problem}")
            return False

    def reset_broken(self) -> None:
        """The user wants to try again: forget that it's broken."""
        with self._lock:
            if self.state in ("broken", "unavailable"):
                self.state, self.problem = "off", ""
                self._avail = None

    # ------------------------------------------------------------------ stopping
    def _stop_vm(self, save: bool = True) -> None:
        if self.state == "setup":                         # (the install runs on - only "Stop setting it up" ends it)
            return
        self._stop_sup.set()
        self._boot_gen += 1
        self._live_gen += 1
        self._close_gui()
        vid = self._id()
        try:
            st = self.cli.state(vid)
            if st in ("running", "paused", "starting"):
                if save:
                    try:
                        self.cli.save(vid)
                    except VBoxError as exc:
                        log.warning("vbox: save failed (%s) - shutting it down", exc)
                        self._shut(vid)
                else:
                    self._shut(vid)
        except (VBoxError, OSError, subprocess.SubprocessError) as exc:
            log.warning("vbox: stop: %s", exc)
        if self.console is not None:
            self.console.close()
        self.console, self.hands, self._frame = None, None, None
        if self.state != "broken":
            self.state = "off"

    def _shut(self, vid: str) -> None:
        self.cli.acpi(vid)
        end = time.monotonic() + 90
        while time.monotonic() < end and self.cli.state(vid) == "running":
            time.sleep(1)
        if self.cli.state(vid) == "running":
            self.cli.poweroff(vid)

    def stop(self) -> None:
        with self._lock:
            was = self.running
            self._stop_vm(save=True)
        if was:
            self.notify("stopped", "My VM is paused - saved to disk; next time it continues right where it was (apps, "
                                   "files and logins stay).")

    def shutdown(self) -> None:
        """A real shutdown (new settings - memory, cores - count from the next start)."""
        with self._lock:
            was = self.running
            self._stop_vm(save=False)
        if was:
            self.notify("stopped", "My VM is shut down - it starts fresh (with your settings) the next time.")

    def stop_on_quit(self) -> None:
        """The app quits: VirtualBox saves the VM by itself (no waiting)."""
        self._stop_sup.set()
        self._boot_gen += 1
        self._live_gen += 1
        self._close_gui()
        if self.console is not None:
            self.console.close()
        if self.running and self.cli.exe is not None:
            try:
                subprocess.Popen([str(self.cli.exe), "controlvm", self._id(), "savestate"], creationflags=vbox.NO_WINDOW,
                                 close_fds=True)
            except OSError as exc:
                log.warning("vbox: save on quit: %s", exc)
        self.state = "off"

    # ------------------------------------------------------------------ what the user sees
    def window(self) -> int:
        if self._gui is None or self._gui.poll() is not None:
            return 0
        from ..desktop import win32

        if self._gui_hwnd and win32.user32.IsWindow(self._gui_hwnd):
            return self._gui_hwnd
        best, area = 0, 0
        for h in _top_windows():
            if win32.window_pid(h) != self._gui.pid or not win32.user32.IsWindowVisible(h):
                continue
            r = win32.frame_bounds(h) or (0, 0, 1, 1)
            a = max(1, (r[2] - r[0]) * (r[3] - r[1]))
            if a > area:
                best, area = h, a
        self._gui_hwnd = best
        return best

    @property
    def window_open(self) -> bool:
        return self.running and self._window_shown and self.window() != 0

    def apply_view(self) -> None:
        if self.cfg.vm.view == "window":
            self.show_window(activate=False)
        else:
            self.hide_window()

    def hide_window(self) -> None:
        self._window_shown = False
        self._close_gui()

    def _close_gui(self) -> None:
        g, self._gui, self._gui_hwnd = self._gui, None, 0
        if g is not None and g.poll() is None:
            try:
                g.kill()                                   # (only VirtualBox's window - the VM runs on)
                g.wait(10)
            except (OSError, subprocess.TimeoutExpired):
                pass

    def show_window(self, activate: bool = True) -> bool:
        exe = self.cli.gui_exe()
        if not self.running or exe is None:
            return False
        if self._gui is None or self._gui.poll() is not None:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 7                             # SW_SHOWMINNOACTIVE
            self._gui = subprocess.Popen([str(exe), "--startvm", self._id(), "--separate"], startupinfo=si,
                                         close_fds=True)
            self._gui_hwnd = 0
            end = time.monotonic() + 20
            while time.monotonic() < end and not self.window():
                time.sleep(0.2)
        self._window_shown = True
        self._user_closed = True                           # (from now on, a stop there is the user's)
        h = self.window()
        if activate and h:
            from ..desktop import inputs

            ctypes.windll.user32.ShowWindow(h, 9)          # SW_RESTORE
            try:
                inputs.bring_to_front(h)
            except RuntimeError:
                pass
        return bool(h)

    # ------------------------------------------------------------------ setting it up
    def setup(self, kind: str, iso: Path | None = None, key: str = "", image_index: int = 0,
              label: str = "") -> None:
        """(A worker thread.)  Set the VM up once: Ubuntu from ubuntu.com (or the user's Windows ISO with their
        own key), installed by VirtualBox by itself in the background, then saved.  The user is told along
        the way; a failed setup removes the half-made VM."""
        with self._lock:
            if self.state in ("starting", "ready", "recovering", "setup"):
                raise VmError("my VM is busy - close it first")
            if kind == "windows" and program_dir() is None:
                raise VmError("my VM agent isn't built yet (run build.py)")
            self._setup_cancel.clear()
            self._run_id = ""                             # (the master copy is what's being set up)
            self.state, self.problem, self.note = "setup", "", "preparing…"
        old = self.info()
        if old is not None and not old.ready and old.uuid and self.cli.exe is not None and self.cli.exists(old.uuid):
            try:                                          # (the cat's own half-made VM from a failed try: it goes)
                vbox.destroy(self.cli, old.uuid)
            except (VBoxError, OSError, subprocess.SubprocessError) as exc:
                log.warning("vbox: removing the half-made VM: %s", exc)
        info = VmInfo(vbox.vm_name(), kind, stage="preparing", label=label)
        vbox.save_info(self.root, info)
        made = False
        try:
            if kind == "linux":
                self._say("Looking up the newest Ubuntu LTS on ubuntu.com…")
                fname, url, sha = vbox.ubuntu_release()
                info.label = "Ubuntu " + (re.search(r"ubuntu-([\d.]+)-", fname) or re.match("(.*)", fname)).group(1)
                iso = self.root / "iso" / fname
                if not iso.exists():
                    self._say(f"Downloading {info.label} from ubuntu.com (about 6 GB - it's checked when done)…",
                              chat=True)
                    last = [0.0]

                    def prog(done: int, total: int) -> None:
                        if total and time.monotonic() - last[0] > 2:
                            last[0] = time.monotonic()
                            self._say(f"downloading {info.label}: {done * 100 // total}% "
                                      f"({done / 2 ** 30:.1f} of {total / 2 ** 30:.1f} GB)")

                    vbox.fetch(url, iso, sha, prog, self._setup_cancel)
            if iso is None or not Path(iso).is_file():
                raise VmError("the install file (ISO) is missing")
            password = self._password(create=True)
            mem, fps, _label = self.settings_now()
            self._fps = fps
            plan = vbox.Plan(kind, Path(iso), mem, self.cpus_now(), self.cfg.vm.network, key, image_index, info.label)
            info.stage = "installing"
            vbox.save_info(self.root, info)
            vmi = vbox.create_vm(self.cli, plan, password, self.root / "vbox", lambda t: self._say(t, chat=True))
            made = True                                   # (only a VM this run made is ever removed)
            vmi.stage = "installing"
            vbox.save_info(self.root, vmi)
            info = vmi
            self._new_console()
            if kind == "windows":
                self.link.folder.mkdir(parents=True, exist_ok=True)
                self.link.reset()
                self.link.settings(live=False, fps=fps, idle_s=4.0)
                self.space_id, self.workspace = None, None
                self._mount()
                token = secrets.token_hex(16)
                (self.link.folder / "vbox-token").write_text(token, encoding="utf-8")
                self.cli.set_prop(vmi.uuid or vmi.name, "/PixelCat/Token", token)
            self._say(f"Installing {info.os_label} in my VM - it runs by itself (often 20-60 minutes). Keep working; "
                      "watch it live in the chat if you like.", chat=True)
            self._wait_installed(kind)
            self._finish_base(info)
            info.ready, info.stage, info.problem = True, "", ""
            vbox.save_info(self.root, info)
            self._avail = None
            self.state, self.note = "off", ""
            self.notify("setup_done", self._done_text(info))
        except Exception as exc:  # noqa: BLE001 - the user is told, the half-made VM goes
            why = "stopped" if self._setup_cancel.is_set() else str(exc) or type(exc).__name__
            log.exception("vbox: setup failed")
            if made and info.uuid:
                try:
                    vbox.destroy(self.cli, info.uuid)     # (with VirtualBox's install files: password, key)
                except (VBoxError, OSError, subprocess.SubprocessError):
                    pass
            info.ready, info.stage, info.problem, info.uuid = False, "", why[:200], ""
            vbox.save_info(self.root, info)
            if self.console is not None:
                self.console.close()
            self.console, self.hands = None, None
            self._avail = None
            self.state, self.note = "off", ""
            self.notify("setup_failed", f"😿 Setting up my VM didn't work: {why[:300]}")

    def cancel_setup(self) -> None:
        self._setup_cancel.set()

    def resume_setup(self) -> None:
        """(A worker thread, when the app starts.)  A setup that was running when the app closed: VirtualBox
        went on installing by itself - watch it again (or say it was cut short)."""
        info = self.info()
        if info is None or info.ready or not info.stage:
            return
        if not info.uuid or self.cli.exe is None or not self.cli.exists(info.uuid):
            info.stage, info.problem = "", "it was cut short (Pixel Cat closed) - Set up my VM starts it again"
            vbox.save_info(self.root, info)
            self._avail = None
            return
        with self._lock:
            if self.state != "off":
                return
            self._setup_cancel.clear()
            self._run_id = ""
            self.state, self.note = "setup", "installing…"
        try:
            if self.cli.state(info.uuid) != "running":
                self.cli.start(info.uuid)
            self._new_console()
            if info.os == "windows":
                self.link.folder.mkdir(parents=True, exist_ok=True)
                self.link.reset()
                self._mount()
                token = secrets.token_hex(16)
                (self.link.folder / "vbox-token").write_text(token, encoding="utf-8")
                self.cli.set_prop(info.uuid, "/PixelCat/Token", token)
            self._say(f"Still setting up my VM ({info.os_label}) - VirtualBox went on installing while I was closed…",
                      chat=True)
            self._wait_installed(info.os)
            self._finish_base(info)
            info.ready, info.stage, info.problem = True, "", ""
            vbox.save_info(self.root, info)
            self._avail = None
            self.state, self.note = "off", ""
            self.notify("setup_done", self._done_text(info))
        except Exception as exc:  # noqa: BLE001
            log.exception("vbox: resumed setup failed")
            try:
                vbox.destroy(self.cli, info.uuid)         # (the half-made VM and its install files: password, key)
            except (VBoxError, OSError, subprocess.SubprocessError):
                pass
            if self.console is not None:
                self.console.close()
            self.console, self.hands = None, None
            info.stage, info.problem, info.uuid = "", str(exc)[:200] or type(exc).__name__, ""
            vbox.save_info(self.root, info)
            self.state, self.note = "off", ""
            self._avail = None
            self.notify("setup_failed", f"😿 Setting up my VM didn't work: {info.problem} (Settings -> Cat's VM -> Set "
                                        "up my VM tries again)")

    def _finish_base(self, info: VmInfo) -> None:
        """The install is done.  The install media go (they hold the account's password - and the Windows key).
        A Linux VM becomes the MASTER COPY: a snapshot of it running (its desktop signed in) that every chat's
        own copy starts from in seconds - then it's switched off for good (only the copies run).  A Windows VM
        is one installation (its license): it's saved and shared by all chats."""
        vid = info.uuid or info.name
        self._live_gen += 1
        if info.os == "linux":
            try:
                self.console.video_hint(*vbox.SCREEN)
            except (VBoxError, OSError):
                pass
            self._tidy_linux()
            time.sleep(self.settle_s)                     # (the desktop settles at its new size)
        vbox.clean_after_setup(self.cli, vid)
        if info.os == "linux":
            self._say("Making the master copy every chat's VM starts from…")
            self.cli.snapshot(vid, vbox.BASE_SNAPSHOT)
            self.cli.poweroff(vid)
            shutil.rmtree(self.root / "iso", ignore_errors=True)
        else:
            self._say("Saving my VM…")
            self.cli.save(vid)
        if self.console is not None:
            self.console.close()
        self.console, self.hands = None, None

    def _tidy_linux(self) -> None:
        """Before the master copy is made: Ubuntu's own questions go (an upgrade offer, the update notifier) so no
        chat's copy starts with a dialog in the way."""
        cmd = ("sudo -n sed -i 's/^Prompt=.*/Prompt=never/' /etc/update-manager/release-upgrades; "
               "sudo -n rm -f /etc/xdg/autostart/update-notifier.desktop; "
               "pkill -f update-manager; pkill -f update-notifier; pkill -f gnome-initial-setup; true")
        res = self._gui_run("/usr/bin/bash", ["-c", cmd], 60.0)
        if res.get("error"):
            log.warning("vbox: tidying the master copy: %s", res["error"])

    @staticmethod
    def _done_text(info: VmInfo) -> str:
        if info.os == "linux":
            return (f"🖥 My VM is set up: {info.os_label} in VirtualBox - installed ONCE. Every chat gets its own copy "
                    "of it when it needs one: ready in seconds, no download, it keeps that chat's apps and files.")
        return (f"🖥 My VM is set up: {info.os_label} in VirtualBox. From now on I work in it in the background - it "
                "keeps its apps and files (one Windows for all chats: its license is for one installation).")

    def _say(self, text: str, chat: bool = False) -> None:
        self.note = text
        info = self.info()
        if info is not None and not info.ready:
            info.stage = text[:120]
            vbox.save_info(self.root, info)
        self.notify("setup" if chat else "setup_progress", f"🖥 {text}" if chat else "")

    def _wait_installed(self, kind: str) -> None:
        """Until the installed system's desktop is up.  A watchdog: when the VM's screen stops changing for
        STUCK_S (even the clock), the installer froze (seen once on a PC where VirtualBox runs through Windows'
        hypervisor) - it's reset and the install starts over by itself, twice at most."""
        vid = self._id()
        start = time.monotonic()
        told = start
        last_pic: bytes | None = None
        last_change = start
        resets = 0
        while True:
            if self._setup_cancel.is_set():
                raise VmError("stopped")
            now = time.monotonic()
            if now - start > vbox.SETUP_MAX_S:
                raise VmError("the install took more than 4 hours")
            st = self.cli.state(vid)
            if st in ("aborted", "gurumeditation", ""):
                raise VmError(f"the VM stopped during the install ({st or 'gone'})")
            if st == "poweroff":
                raise VmError("the VM switched itself off during the install - open VirtualBox to see why")
            if kind == "windows" and now - start < 90:
                try:
                    if self.console is None:
                        raise VmError("stopped")
                    self.console.scancodes([0x39, 0xB9])      # ("Press any key to boot from CD or DVD")
                except (VBoxError, OSError):
                    pass
            if self._up(kind == "windows"):
                return
            try:
                pic = hashlib.md5(self.console.screenshot()[0]).digest()
            except (VBoxError, OSError, AttributeError):
                pic = last_pic
            if pic != last_pic:
                last_pic, last_change = pic, now
            elif now - last_change > STUCK_S:
                if resets >= 2:
                    raise VmError("the install got stuck three times (the VM froze) - try again later, or with a smaller "
                                  "VM size")
                resets += 1
                log.warning("vbox: the install froze (screen unchanged %d s) - reset %d", int(now - last_change), resets)
                self._say("The install got stuck (the VM froze) - starting it over, by itself…", chat=True)
                self.cli.reset(vid)
                last_change = now
            if now - told > 600:
                told = now
                self._say(f"Still installing {self.info().os_label if self.info() else 'it'} "
                          f"({int((now - start) // 60)} minutes so far)…", chat=True)
            else:
                self.note = f"installing ({int((now - start) // 60)} min)…"
            time.sleep(3.0)

    def delete_vm(self) -> None:
        """(A worker thread.)  Remove the cat's VirtualBox VM for good - every chat's copy, then the master copy
        (the VM spaces stay)."""
        with self._lock:
            if self.running:
                self._stop_vm(save=False)
            info = self.info()
            ids = [str(c.get("uuid") or "") for c in (info.clones.values() if info is not None else [])]
            ids.append(self._base_id())
            failed = []
            for vid in ids:                               # (every chat's copy first: they hang on the master's disk)
                if not vid or self.cli.exe is None or not self.cli.exists(vid):
                    continue
                try:
                    vbox.destroy(self.cli, vid, inside=self.root / "vbox")
                except (VBoxError, OSError, subprocess.SubprocessError) as exc:
                    failed.append(f"{vid}: {exc}")
            if self.cli.exe is not None:
                vbox.forget_media(self.cli, self.root / "vbox")
            vbox.save_info(self.root, None)
            self._creds_store().set("vm:" + vbox.vm_name(), None)
            self._avail = None
            self._run_id = ""
            self.state, self.problem = "off", ""
            if failed:
                log.warning("vbox: delete: %s", "; ".join(failed))
                raise VmError("VirtualBox couldn't remove all of it - open VirtualBox and delete what's left of "
                              f"'{vbox.vm_name()}'")


def _top_windows() -> list[int]:
    from ctypes import wintypes

    out: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(h, _l):  # type: ignore[no-untyped-def]
        out.append(int(h))
        return True

    ctypes.windll.user32.EnumWindows(cb, 0)
    return out
