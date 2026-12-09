"""VirtualBox: the cat's VM.

Oracle VirtualBox (free and open source - GPL.  Never its "Extension Pack": companies must pay for
that one, and the cat doesn't need it) runs a full VM that KEEPS what's in it: installed apps, files,
logins.  The cat's VM is
* a free Linux (Ubuntu LTS, downloaded from ubuntu.com, its SHA-256 checked) - driven from OUTSIDE:
  the cat sees its screen and uses its mouse and keyboard through VirtualBox (vboxhands.py), or
* Windows 11 - only with the user's OWN license key for it (a VM needs a license of its own - never
  this PC's) and Microsoft's ISO the user downloaded; inside runs the cat's agent (guest.py).

Here: finding and checking VirtualBox, installing it (admin rights - only after the user's yes), the
VM's lifecycle (VBoxManage), its console (VirtualBox's COM API: screen, mouse, keyboard, programs
inside) and setting it up (VirtualBox's unattended install + Pixel Cat's own section in its
first-start script).  The cat's VM manager is vboxmanager.py.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import secrets
import string
import subprocess
import threading
import time
import winreg
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

NO_WINDOW = 0x08000000
MIN_VERSION = (7, 0)
USER = "cat"
SHARE_PROGRAM, SHARE_LINK, SHARE_SPACE, SHARE_WORKSPACE = ("PixelCatProgram", "PixelCatLink", "PixelCatSpace",
                                                          "PixelCatWorkspace")
LINUX_HOME = f"/home/{USER}"
LINUX_SPACE, LINUX_WORKSPACE = f"{LINUX_HOME}/Cat", f"{LINUX_HOME}/Workspace"
SCREEN = (1600, 900)                   # the VM's screen: what the AI sees, 1:1
PNG = 0x20474E50                       # BitmapFormat_PNG
DOWNLOADS = "https://download.virtualbox.org/virtualbox/"
VC_REDIST = "https://aka.ms/vs/17/release/vc_redist.x64.exe"
UBUNTU = "https://releases.ubuntu.com/noble/"
WINDOWS_ISO_PAGE = "https://www.microsoft.com/software-download/windows11"
KEY_RE = re.compile(r"^[A-Z0-9]{5}(-[A-Z0-9]{5}){4}$")
LINUX_DISK_GB, WINDOWS_DISK_GB = 48, 80          # dynamic disks: they only take what's used
SETUP_MAX_S = 4 * 3600.0
BASE_SNAPSHOT = "Pixel Cat master copy"          # the set-up Linux VM, running: every chat's copy starts from it
# The VM asks WINDOWS for names (not the DNS servers of one network card, handed over once): it keeps working when
# the PC switches network (Wi-Fi, cable, mobile, VPN) - seen: the install's apt-get update failed without it.
NAT_DNS = ["--natdnshostresolver1", "on"]


class VBoxError(Exception):
    """VirtualBox can't do it - in plain words."""


def vm_root(create: bool = True) -> Path:
    """%LOCALAPPDATA%\\PixelCat\\vm - the VM (vbox\\), the link folder, the VM spaces."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    p = Path(base) / "PixelCat" / "vm"
    if create:
        p.mkdir(parents=True, exist_ok=True)
    return p


def check_share(host: Path) -> None:
    """Pixel Cat's own data (keys, logins, the cat's browser) is never shared with the VM - only the VM's own
    folders (link, VM spaces), the program and the chat's workspace."""
    from .. import paths

    h = Path(host).resolve()
    data = paths.data_dir().resolve()
    own_local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local").resolve() / "PixelCat"
    root = vm_root(create=False).resolve()
    if h == data or data in h.parents or h in data.parents or (
            (h == own_local or own_local in h.parents or h in own_local.parents) and not (h == root or root in h.parents)):
        raise VBoxError(f"{h} holds Pixel Cat's own data - never shared with the VM")


def virtualization() -> bool:
    """VT-x/AMD-V on - or a hypervisor runs already (then the CPU flag reads off, but VMs work)."""
    import ctypes

    try:
        if ctypes.windll.kernel32.IsProcessorFeaturePresent(21):          # PF_VIRT_FIRMWARE_ENABLED
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        out = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                              "(Get-CimInstance Win32_ComputerSystem).HypervisorPresent"], capture_output=True,
                             text=True, timeout=20, creationflags=NO_WINDOW).stdout
        return "true" in out.lower()
    except (OSError, subprocess.SubprocessError):
        return False


def _reg(root: Any, key: str, name: str) -> Any:
    try:
        with winreg.OpenKey(root, key) as k:
            return winreg.QueryValueEx(k, name)[0]
    except OSError:
        return None


def install_dir() -> Path | None:
    """VirtualBox's folder (None: not installed).  PIXELCAT_VBOX_DIR overrides it (tests)."""
    test = os.environ.get("PIXELCAT_VBOX_DIR")
    if test is not None:
        return Path(test) if (Path(test) / "VBoxManage.exe").exists() else None
    for d in (os.environ.get("VBOX_MSI_INSTALL_PATH"), os.environ.get("VBOX_INSTALL_PATH"),
              _reg(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Oracle\VirtualBox", "InstallDir"),
              str(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Oracle" / "VirtualBox")):
        if d and (Path(d) / "VBoxManage.exe").exists():
            return Path(d)
    return None


def vm_name() -> str:
    inst = os.environ.get("PIXELCAT_INSTANCE", "").strip()
    return "Pixel Cat VM" + (f" ({inst})" if inst else "")


def parse_version(text: str) -> tuple[int, ...]:
    m = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    return tuple(int(x) for x in m.groups() if x is not None) if m else ()


# ------------------------------------------------------------------ the cat's VM (no secrets in here)
@dataclass
class VmInfo:
    """The VM set up once (the master copy) - and, for a Linux VM, every chat's own copy of it."""
    name: str
    os: str = "linux"                  # linux | windows
    uuid: str = ""
    created: float = 0.0
    ready: bool = False                # set up and usable
    stage: str = ""                    # while it's being set up: what happens
    problem: str = ""                  # the last setup failed: why
    label: str = ""                    # "Ubuntu 24.04", "Windows 11 Pro"
    clones: dict[str, dict[str, Any]] = field(default_factory=dict)   # VM space id -> {"uuid", "name", "created"}

    @property
    def os_label(self) -> str:
        return self.label or ("Windows 11" if self.os == "windows" else "Ubuntu Linux")


def info_path(root: Path) -> Path:
    return root / "vbox.json"


def load_info(root: Path) -> VmInfo | None:
    try:
        data = json.loads(info_path(root).read_text(encoding="utf-8"))
        return VmInfo(**{k: v for k, v in data.items() if k in VmInfo.__dataclass_fields__})
    except (OSError, ValueError, TypeError):
        return None


def save_info(root: Path, info: VmInfo | None) -> None:
    p = info_path(root)
    if info is None:
        p.unlink(missing_ok=True)
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(asdict(info)), encoding="utf-8")
    os.replace(tmp, p)


def new_password() -> str:
    """The VM account's password (letters and digits: safe in every script) - kept in keys.dat."""
    abc = string.ascii_letters + string.digits
    return "".join(secrets.choice(abc) for _ in range(20))


# ------------------------------------------------------------------ can this PC run it?
@dataclass
class VBoxAvailability:
    installed: bool = False
    version: str = ""
    virtualization: bool = True
    vm: VmInfo | None = None
    can_elevate: str = "no"            # "yes" (an admin: a YES in Windows' prompt) | "password" (an admin's name and
    #                                    password) | "no"
    hypervisor: bool = False           # Windows' own hypervisor runs: VirtualBox works through it (slower)

    @property
    def version_ok(self) -> bool:
        return bool(self.version) and parse_version(self.version)[:2] >= MIN_VERSION

    @property
    def ready(self) -> bool:
        return self.installed and self.version_ok and self.virtualization and self.vm is not None and self.vm.ready

    def problem(self) -> str:
        if not self.installed:
            return ("VirtualBox isn't installed - I can install it for you (Settings -> Cat's VM -> Install "
                    "VirtualBox; Windows asks for admin rights once).")
        if not self.version_ok:
            return (f"VirtualBox {self.version} is too old - 7.0 or newer is needed (Settings -> Cat's VM -> Install "
                    "VirtualBox updates it).")
        if not self.virtualization:
            return ("Virtualization is switched off in this PC's firmware (BIOS/UEFI), so no VM can run. Someone who "
                    "knows the PC can switch it on (often called Intel VT-x / AMD-V or SVM).")
        if self.vm is None:
            return "my VirtualBox VM isn't set up yet (Settings -> Cat's VM -> Set up my VM)."
        if not self.vm.ready:
            if self.vm.stage:
                return f"my VirtualBox VM is still being set up ({self.vm.stage})."
            return ("setting up my VirtualBox VM didn't finish" + (f" ({self.vm.problem})" if self.vm.problem else "")
                    + " - Settings -> Cat's VM -> Set up my VM tries again.")
        return ""


def check(cli: "VBoxCli | None" = None, root: Path | None = None) -> VBoxAvailability:
    """Everything read without admin rights."""
    from ..desktop import elevation

    a = VBoxAvailability()
    cli = cli or VBoxCli()
    a.installed = cli.exe is not None
    if a.installed:
        try:
            a.version = cli.version()
        except (VBoxError, OSError, subprocess.SubprocessError) as exc:
            log.warning("vbox: version: %s", exc)
        try:
            host = cli.run("list", "hostinfo", timeout=30)
            a.virtualization = "HW virtualization: yes" in host or virtualization()
        except (VBoxError, OSError, subprocess.SubprocessError):
            a.virtualization = virtualization()
    else:
        a.virtualization = virtualization()
    try:
        import ctypes

        a.hypervisor = not ctypes.windll.kernel32.IsProcessorFeaturePresent(21) and a.virtualization
    except Exception:  # noqa: BLE001
        pass
    a.vm = load_info(root or vm_root(create=False))
    if a.vm is not None and a.installed and a.vm.ready and not cli.exists(a.vm.uuid or a.vm.name):
        a.vm.ready, a.vm.problem = False, "the VM was deleted in VirtualBox"
    try:
        kind = elevation.elevation_type()
    except Exception:  # noqa: BLE001
        kind = 0
    a.can_elevate = "yes" if kind in (2, 3) else "password"
    return a


# ------------------------------------------------------------------ VBoxManage
class VBoxCli:
    """VirtualBox's command line - for everything that isn't the console (that's COM: ``Console``)."""

    def __init__(self, folder: Path | None = None) -> None:
        self.folder = folder or install_dir()
        self.exe = (self.folder / "VBoxManage.exe") if self.folder else None

    def run(self, *args: str, timeout: float = 120.0, check: bool = True) -> str:
        if self.exe is None:
            raise VBoxError("VirtualBox isn't installed")
        r = subprocess.run([str(self.exe), *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, creationflags=NO_WINDOW)
        if check and r.returncode != 0:
            raise VBoxError(_error_text(r.stderr or r.stdout) or f"VBoxManage {args[0]} failed ({r.returncode})")
        return r.stdout

    def version(self) -> str:
        return self.run("--version", timeout=30).strip()

    def info(self, vm: str) -> dict[str, str]:
        """showvminfo --machinereadable as a dict ({} when there's no such VM)."""
        try:
            out = self.run("showvminfo", vm, "--machinereadable", timeout=60)
        except VBoxError:
            return {}
        data: dict[str, str] = {}
        for line in out.splitlines():
            k, sep, v = line.partition("=")
            if sep:
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] == '"':          # (quoted values escape \ and ")
                    v = v[1:-1].replace('\\"', '"').replace("\\\\", "\\")
                data[k.strip().strip('"')] = v
        return data

    def exists(self, vm: str) -> bool:
        return bool(vm) and bool(self.info(vm))

    def state(self, vm: str) -> str:
        """poweroff | running | saved | paused | aborted | gurumeditation | starting | ... ("" - no such VM)"""
        return self.info(vm).get("VMState", "")

    def start(self, vm: str) -> None:
        self.run("startvm", vm, "--type", "headless", timeout=240)

    def save(self, vm: str) -> None:
        self.run("controlvm", vm, "savestate", timeout=600)

    def acpi(self, vm: str) -> None:
        self.run("controlvm", vm, "acpipowerbutton", timeout=60)

    def poweroff(self, vm: str) -> None:
        self.run("controlvm", vm, "poweroff", timeout=120)

    def reset(self, vm: str) -> None:
        self.run("controlvm", vm, "reset", timeout=60)

    def resume(self, vm: str) -> None:
        self.run("controlvm", vm, "resume", timeout=60)

    def modify(self, vm: str, *args: str) -> None:
        self.run("modifyvm", vm, *args, timeout=120)

    def share(self, vm: str, name: str, host: Path, readonly: bool, mount: str | None = None) -> None:
        """A shared folder for the running VM (transient: it goes with the VM's session)."""
        args = ["sharedfolder", "add", vm, "--name", name, "--hostpath", str(host), "--transient"]
        if readonly:
            args.append("--readonly")
        if mount:
            args += ["--automount", f"--auto-mount-point={mount}"]
        self.run(*args, timeout=60)

    def unshare(self, vm: str, name: str) -> None:
        self.run("sharedfolder", "remove", vm, "--name", name, "--transient", timeout=60, check=False)

    def set_prop(self, vm: str, key: str, value: str) -> None:
        """A guest property (never a secret: the value is on a command line)."""
        self.run("guestproperty", "set", vm, key, value, timeout=60)

    def prop(self, vm: str, key: str) -> str | None:
        out = self.run("guestproperty", "get", vm, key, timeout=60, check=False).strip()
        return out[len("Value:"):].strip() if out.startswith("Value:") else None

    def video_hint(self, vm: str, w: int, h: int) -> None:
        self.run("controlvm", vm, "setvideomodehint", str(w), str(h), "32", timeout=60, check=False)

    def eject(self, vm: str) -> None:
        """Take the install media out of every DVD drive."""
        info = self.info(vm)
        for k, v in info.items():
            m = re.match(r"^(.+)-(\d+)-(\d+)$", k)
            if m and v.lower().endswith((".iso", ".viso")):
                self.run("storageattach", vm, "--storagectl", m.group(1), "--port", m.group(2), "--device",
                         m.group(3), "--medium", "emptydrive", timeout=60, check=False)

    def delete(self, vm: str) -> None:
        self.run("unregistervm", vm, "--delete", timeout=300)

    # snapshots and copies ------------------------------------------------------------
    def snapshots(self, vm: str) -> list[str]:
        return [v for k, v in self.info(vm).items() if k.startswith("SnapshotName")]

    def snapshot(self, vm: str, name: str) -> None:
        """A snapshot - of a running VM WITH its running state (a copy made from it starts right there).  The VM
        pauses while it's saved: a LIVE snapshot (--live) never finished on a busy Ubuntu under Windows' hypervisor
        (it copies memory while the VM keeps changing it)."""
        self.run("snapshot", vm, "take", name, timeout=3600)

    def clone(self, vm: str, snapshot: str, name: str, folder: Path) -> str:
        """A LINKED copy from a snapshot: made in seconds, it only stores what changes in it (the master
        copy's disk is shared, read-only).  Returns its UUID."""
        folder.mkdir(parents=True, exist_ok=True)
        self.run("clonevm", vm, "--snapshot", snapshot, "--options", "link", "--options", "keepallmacs", "--name",
                 name, "--basefolder", str(folder), "--register", timeout=1800)
        uuid = self.info(name).get("UUID", "")
        if not uuid:
            raise VBoxError("VirtualBox didn't make the copy")
        return uuid

    def discard_state(self, vm: str) -> None:
        self.run("discardstate", vm, timeout=120)

    def gui_exe(self) -> Path | None:
        return (self.folder / "VirtualBoxVM.exe") if self.folder else None

    def templates(self) -> Path | None:
        return (self.folder / "UnattendedTemplates") if self.folder else None

    def detect(self, iso: Path) -> dict[str, Any]:
        """What's on an install ISO: {"ostype", "version", "images": [(index, name)]}."""
        out = self.run("unattended", "detect", f"--iso={iso}", "--machine-readable", timeout=120)
        raw: dict[str, str] = {}
        for line in out.splitlines():
            k, sep, v = line.partition("=")
            if sep:
                raw[k.strip()] = v.strip().strip('"')
        names = {int(m.group(1)): v for k, v in raw.items() if (m := re.match(r"ImageName(\d+)$", k))}
        if not names:
            human = self.run("unattended", "detect", f"--iso={iso}", timeout=120, check=False)
            names = {int(m.group(1)): m.group(2).strip()
                     for m in re.finditer(r"Image\s*#?\s*(\d+)\s*[=:]\s*(.+)", human)}
        return {"ostype": raw.get("OSTypeId", ""), "version": raw.get("OSVersion", ""),
                "images": sorted(names.items())}


def _error_text(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    msgs = [ln.split("error:", 1)[1].strip() for ln in lines if ln.lower().startswith("vboxmanage.exe: error:")]
    return (msgs[0] if msgs else lines[-1] if lines else "")[:300]


# ------------------------------------------------------------------ the console (COM)
class Console:
    """One running VM's screen, mouse, keyboard and programs - VirtualBox's COM API, from ONE thread of
    its own (COM objects stay in the thread that made them; everyone else hands it jobs)."""

    def __init__(self, vm: str) -> None:
        self.vm = vm
        self._q: queue.Queue[Any] = queue.Queue()
        self._th: threading.Thread | None = None
        self._lock = threading.Lock()

    # the thread -----------------------------------------------------------------
    def call(self, fn: Callable[[dict[str, Any]], Any], timeout: float = 60.0) -> Any:
        with self._lock:
            if self._th is None or not self._th.is_alive():
                self._th = threading.Thread(target=self._loop, name="vbox-console", daemon=True)
                self._th.start()
        box: dict[str, Any] = {"done": threading.Event()}
        self._q.put((fn, box))
        if not box["done"].wait(timeout):
            raise VBoxError("VirtualBox didn't answer in time")
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def close(self) -> None:
        with self._lock:
            if self._th is not None and self._th.is_alive():
                self._q.put(None)

    def _loop(self) -> None:
        import pythoncom

        try:
            pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
        except pythoncom.com_error:
            pass
        st: dict[str, Any] = {}
        try:
            while True:
                job = self._q.get()
                if job is None:
                    break
                fn, box = job
                try:
                    box["value"] = fn(st)
                except Exception as exc:  # noqa: BLE001 - the caller gets it
                    if _is_com_error(exc):
                        self._unlock(st)                  # (a stale session: the next job locks afresh)
                        exc = VBoxError(_com_text(exc))
                    box["error"] = exc
                box["done"].set()
        finally:
            self._unlock(st)

    @staticmethod
    def _unlock(st: dict[str, Any]) -> None:
        for key in ("guest",):
            g = st.pop(key, None)
            if g is not None:
                try:
                    g.Close()
                except Exception:  # noqa: BLE001
                    pass
        s = st.pop("session", None)
        st.pop("console", None)
        if s is not None:
            try:
                s.UnlockMachine()
            except Exception:  # noqa: BLE001
                pass

    def _console(self, st: dict[str, Any]) -> Any:
        s = st.get("session")
        if s is not None:
            try:
                if int(s.State) == 2 and st["console"] is not None:          # SessionState_Locked
                    return st["console"]
            except Exception:  # noqa: BLE001
                pass
            self._unlock(st)
        import win32com.client as wc

        vb = st.get("vbox")
        if vb is None:
            vb = st["vbox"] = wc.Dispatch("VirtualBox.VirtualBox")
        m = vb.FindMachine(self.vm)
        s = wc.Dispatch("VirtualBox.Session")
        m.LockMachine(s, 1)                                                  # LockType_Shared
        con = s.Console
        if con is None:
            s.UnlockMachine()
            raise VBoxError("the VM isn't running")
        st.update(session=s, console=con)
        return con

    # screen, mouse, keyboard -----------------------------------------------------
    def size(self) -> tuple[int, int]:
        def job(st: dict[str, Any]) -> tuple[int, int]:
            r = self._console(st).Display.GetScreenResolution(0)
            return int(r[0]), int(r[1])
        return self.call(job)

    def screenshot(self) -> tuple[bytes, int, int]:
        """The VM's screen as PNG bytes (without the pointer - the caller draws it)."""
        def job(st: dict[str, Any]) -> tuple[bytes, int, int]:
            d = self._console(st).Display
            r = d.GetScreenResolution(0)
            w, h = int(r[0]), int(r[1])
            return bytes(d.TakeScreenShotToArray(0, w, h, PNG)), w, h
        return self.call(job)

    def mouse(self, x: int, y: int, buttons: int = 0, dz: int = 0, dw: int = 0) -> None:
        """Absolute pointer (x, y in screen pixels from 0); buttons: 1 left, 2 right, 4 middle, 8/16 back/forward;
        dz > 0 scrolls down, dw > 0 right."""
        def job(st: dict[str, Any]) -> None:
            self._console(st).Mouse.PutMouseEventAbsolute(int(x) + 1, int(y) + 1, int(dz), int(dw), int(buttons))
        self.call(job)

    def absolute(self) -> bool:
        return bool(self.call(lambda st: self._console(st).Mouse.AbsoluteSupported))

    def scancodes(self, codes: list[int]) -> None:
        if codes:
            self.call(lambda st: self._console(st).Keyboard.PutScancodes([int(c) for c in codes]))

    def release_keys(self) -> None:
        try:
            self.call(lambda st: self._console(st).Keyboard.ReleaseKeys(), timeout=10)
        except (VBoxError, OSError):
            pass

    def additions(self) -> int:
        """Guest Additions run level: 0 none, 1 system, 2 userland, 3 desktop (someone's signed in)."""
        return int(self.call(lambda st: self._console(st).Guest.AdditionsRunLevel))

    def desktop_up(self, user: str = "") -> bool:
        """``user`` is signed in to the VM's desktop.  Windows: run level 3.  Linux's Guest Additions stop at 2
        (seen with 7.2): then VBoxClient's seamless service - it only runs inside a signed-in desktop session - is
        active.  (The signed-in list is no proof: VirtualBox empties it, and after waking from a saved state the
        Guest Additions don't send it again until it changes.)"""
        def job(st: dict[str, Any]) -> bool:
            con = self._console(st)
            g = con.Guest
            level = int(g.AdditionsRunLevel)
            if level >= 3:
                return True
            if level < 2:
                return False
            users = [u for u in re.split(r"[,\s]+", str(con.Machine.GetGuestPropertyValue(
                "/VirtualBox/GuestInfo/OS/LoggedInUsersList") or "")) if u]
            if user and users and user not in users:
                return False
            active = {int(f.Type) for f in g.Facilities if int(f.Status) == 50}      # (Active)
            return 1000 in active or (1100 in active and bool(users))               # Seamless / Graphics
        return bool(self.call(job))

    def prop(self, key: str) -> str:
        return str(self.call(lambda st: self._console(st).Machine.GetGuestPropertyValue(key)) or "")

    def video_hint(self, w: int, h: int) -> None:
        def job(st: dict[str, Any]) -> None:
            self._console(st).Display.SetVideoModeHint(0, True, False, 0, 0, int(w), int(h), 32, True)
        self.call(job)

    # programs inside ---------------------------------------------------------------
    def run(self, user: str, password: str, exe: str, args: list[str], env: list[str] | None = None,
            wait_s: float = 0.0, cwd: str = "", cancel: threading.Event | None = None) -> dict[str, Any]:
        """Start a program in the VM as ``user`` (the password goes through COM - never a command line).
        wait_s > 0: wait for it (with its output), else it's only started.  ``cancel`` (STOP) ends it."""
        key = "proc-" + secrets.token_hex(6)                              # (each call its own: they may overlap)

        def guest(st: dict[str, Any]) -> Any:
            g = st.get("guest")
            if g is not None:
                try:
                    if int(g.Status) == 100:                                # GuestSessionStatus_Started
                        return g
                except Exception:  # noqa: BLE001
                    pass
                st.pop("guest", None)
            g = self._console(st).Guest.CreateSession(user, password, "", "PixelCat")
            g.WaitForArray([1], 30000)                                     # GuestSessionWaitForFlag_Start
            if int(g.Status) != 100:
                raise VBoxError("the VM doesn't take programs yet (its Guest Additions aren't running)")
            st["guest"] = g
            return g

        def start(st: dict[str, Any]) -> Any:
            flags = [16, 32] if wait_s > 0 else [1]                        # WaitForStdOut/Err | WaitForProcessStartOnly
            p = guest(st).ProcessCreate(exe, [exe, *args], cwd, list(env or []), flags, 0)   # (0: no time limit)
            p.WaitForArray([1], 30000)                                     # ProcessWaitForFlag_Start
            st[key] = p
            return int(p.PID or 0)

        pid = self.call(start, timeout=60)
        if wait_s <= 0:
            self.call(lambda st: st.pop(key, None))
            return {"started": True, "pid": pid}
        out: list[bytes] = []
        end = time.monotonic() + wait_s

        def poll(st: dict[str, Any]) -> tuple[int, int]:
            p = st.get(key)
            if p is None:
                raise VBoxError("the VM lost track of the program (it was restarted?)")
            for handle in (1, 2):
                try:
                    data = p.Read(handle, 65536, 0)
                    if data:
                        out.append(bytes(data))
                except Exception:  # noqa: BLE001
                    pass
            return int(p.Status), int(p.ExitCode if int(p.Status) >= 500 else -1)

        def stop(st: dict[str, Any]) -> None:
            p = st.pop(key, None)
            if p is not None:
                try:
                    if int(p.Status) < 500:
                        p.Terminate()
                except Exception:  # noqa: BLE001
                    pass

        status, code = 100, -1
        try:
            while time.monotonic() < end:
                if cancel is not None and cancel.is_set():
                    self.call(stop)
                    return {"error": "stopped", "cancelled": True}
                status, code = self.call(poll)
                if status >= 500:
                    break
                time.sleep(0.25)
        finally:
            self.call(lambda st: st.pop(key, None))
        text = b"".join(out).decode("utf-8", errors="replace")
        if status < 500:
            return {"started": True, "running": True, "output": text[-4000:]}
        return {"started": True, "exit": code, "output": text[-4000:]}


def _is_com_error(exc: BaseException) -> bool:
    return type(exc).__name__ == "com_error"


def _com_text(exc: BaseException) -> str:
    try:
        info = exc.args[2] if len(exc.args) > 2 else None             # (source, text, ...)
        if info and info[2]:
            return str(info[2]).strip()[:300]
    except Exception:  # noqa: BLE001
        pass
    return str(exc)[:300]


# ------------------------------------------------------------------ downloads
def fetch(url: str, dest: Path, sha256: str = "", progress: Callable[[int, int], None] | None = None,
          cancel: threading.Event | None = None) -> Path:
    """Download (resuming a half-done one), checking the SHA-256 when it's known."""
    import requests

    part = dest.with_name(dest.name + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha256()
    done = 0
    if part.exists() and sha256:
        with open(part, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
                done += len(chunk)
    else:
        part.unlink(missing_ok=True)
    headers = {"User-Agent": "PixelCat"}
    if done:
        headers["Range"] = f"bytes={done}-"
    with requests.get(url, stream=True, timeout=(20, 120), headers=headers) as r:
        if r.status_code == 416:                       # (already complete)
            pass
        else:
            r.raise_for_status()
            if done and r.status_code != 206:          # (no resume: start over)
                done, h = 0, hashlib.sha256()
            total = done + int(r.headers.get("Content-Length") or 0)
            with open(part, "ab" if done else "wb") as fh:
                for chunk in r.iter_content(1 << 20):
                    if cancel is not None and cancel.is_set():
                        raise VBoxError("stopped")
                    fh.write(chunk)
                    h.update(chunk)
                    done += len(chunk)
                    if progress is not None:
                        progress(done, total)
    if sha256 and h.hexdigest().lower() != sha256.lower():
        part.unlink(missing_ok=True)
        raise VBoxError(f"the download of {dest.name} is damaged (its checksum doesn't match) - try again")
    os.replace(part, dest)
    return dest


def ubuntu_release() -> tuple[str, str, str]:
    """The newest Ubuntu 24.04 LTS desktop ISO: (file name, url, sha256) - from ubuntu.com's checksum list."""
    import requests

    r = requests.get(UBUNTU + "SHA256SUMS", timeout=30, headers={"User-Agent": "PixelCat"})
    r.raise_for_status()
    return pick_ubuntu(r.text)


def pick_ubuntu(sums: str) -> tuple[str, str, str]:
    best: tuple[tuple[int, ...], str, str] | None = None
    for m in re.finditer(r"([0-9a-f]{64})\s+\*?(ubuntu-([\d.]+)-desktop-amd64\.iso)", sums):
        ver = tuple(int(x) for x in m.group(3).split(".") if x.isdigit())
        if best is None or ver > best[0]:
            best = (ver, m.group(2), m.group(1))
    if best is None:
        raise VBoxError("ubuntu.com's list has no desktop ISO")
    return best[1], UBUNTU + best[1], best[2]


# ------------------------------------------------------------------ installing VirtualBox
def latest_installer() -> tuple[str, str, str]:
    """(version, url, sha256) of VirtualBox's newest Windows installer - from virtualbox.org."""
    import requests

    ver = requests.get(DOWNLOADS + "LATEST-STABLE.TXT", timeout=30).text.strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", ver):
        raise VBoxError("virtualbox.org didn't say which version is the newest")
    sums = requests.get(f"{DOWNLOADS}{ver}/SHA256SUMS", timeout=30).text
    name, sha = pick_installer(sums, ver)
    return ver, f"{DOWNLOADS}{ver}/{name}", sha


def pick_installer(sums: str, ver: str) -> tuple[str, str]:
    for m in re.finditer(r"([0-9a-f]{64})\s+\*?(VirtualBox-" + re.escape(ver) + r"-\d+-Win\.exe)", sums):
        return m.group(2), m.group(1)
    raise VBoxError(f"virtualbox.org has no Windows installer for {ver}")


def vc_runtime_ok() -> bool:
    """VirtualBox 7.1+ needs Microsoft's Visual C++ runtime (2019 or newer)."""
    if _reg(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\X64", "Installed") != 1:
        return False
    v = parse_version(str(_reg(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\X64",
                               "Version") or "").lstrip("v"))
    return v[:2] >= (14, 20)


def install_virtualbox(folder: Path, progress: Callable[[str], None],
                       cancel: threading.Event | None = None) -> tuple[bool, str]:
    """Download VirtualBox (and Microsoft's Visual C++ runtime if it's missing), check both (checksum,
    Windows' signature check: Oracle / Microsoft) and install them silently - with ONE admin prompt.
    The caller asked the user first.  Returns (done, message)."""
    from ..desktop import control
    from ..installer import signature_of

    if os.environ.get("PIXELCAT_NO_ADMIN"):               # (tests: never an admin prompt on the PC running them)
        return False, "admin rights are off in this test run"
    folder.mkdir(parents=True, exist_ok=True)
    progress("Looking up the newest VirtualBox on virtualbox.org…")
    ver, url, sha = latest_installer()
    setup = folder / Path(url).name
    last = [0.0]

    def prog(done: int, total: int) -> None:
        if total and time.monotonic() - last[0] > 3:
            last[0] = time.monotonic()
            progress(f"Downloading VirtualBox {ver}… {done * 100 // total}%")

    fetch(url, setup, sha, prog, cancel)
    status, signer = signature_of(setup)
    if status != "Valid" or "Oracle" not in signer:
        setup.unlink(missing_ok=True)
        return False, f"the VirtualBox installer's signature didn't check out ({status} {signer[:60]}) - I didn't run it"
    steps = []
    if not vc_runtime_ok():
        progress("Downloading Microsoft's Visual C++ runtime (VirtualBox needs it)…")
        vc = fetch(VC_REDIST, folder / "vc_redist.x64.exe", "", None, cancel)
        status, signer = signature_of(vc)
        if status != "Valid" or "Microsoft Corporation" not in signer:
            vc.unlink(missing_ok=True)
            return False, "the Visual C++ runtime's signature didn't check out - I didn't run it"
        steps.append(f"$p = Start-Process -Wait -PassThru -FilePath '{_ps(vc)}' -ArgumentList "
                     "'/install','/quiet','/norestart'; $codes += 'vc ' + $p.ExitCode")
    res = folder / "install-result.txt"
    res.unlink(missing_ok=True)
    msi = "VBOX_INSTALLDESKTOPSHORTCUT=0 VBOX_INSTALLQUICKLAUNCHSHORTCUT=0 VBOX_START=0 VBOX_REGISTERFILEEXTENSIONS=0"
    steps.append(f"$p = Start-Process -Wait -PassThru -FilePath '{_ps(setup)}' -ArgumentList "
                 f"'--silent','--ignore-reboot','--msiparams','\"{msi}\"'; $codes += 'vbox ' + $p.ExitCode")
    script = ("$codes = @(); try { " + "; ".join(steps) + f"; Set-Content -LiteralPath '{_ps(res)}' -Value "
              f"('done ' + ($codes -join ' ')) }} catch {{ Set-Content -LiteralPath '{_ps(res)}' -Value ('error ' + "
              "$_.Exception.Message) }")
    progress("Installing VirtualBox - answer Windows' admin prompt (your network may drop for a few seconds)…")
    import base64

    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")       # (no quoting trouble)
    ok, why = control._shell_execute_admin("powershell.exe", f"-NoProfile -ExecutionPolicy Bypass -EncodedCommand "
                                           f"{encoded}", 0, 1800 * 1000)
    if not ok:
        return False, why
    end = time.time() + 15
    while not res.exists() and time.time() < end:
        time.sleep(0.3)
    text = res.read_text(encoding="utf-8", errors="replace").strip() if res.exists() else ""
    codes = dict(re.findall(r"(vc|vbox) (-?\d+)", text))
    if text.startswith("done") and codes.get("vbox") in ("0", "3010") and install_dir() is not None:
        for f in (setup, folder / "vc_redist.x64.exe"):
            f.unlink(missing_ok=True)
        return True, f"VirtualBox {ver} is installed." + (" (Windows wants a restart some time.)"
                                                           if codes.get("vbox") == "3010" else "")
    if text.startswith("error"):
        return False, text[6:]
    return False, f"the installer stopped ({text or 'no answer'})"


def _ps(p: Path) -> str:
    return str(p).replace("'", "''")


# ------------------------------------------------------------------ setting the VM up
@dataclass
class Plan:
    os: str                            # linux | windows
    iso: Path
    memory_mb: int
    cpus: int
    network: bool = True
    key: str = ""                      # windows: the user's OWN key (only in the answer file during the install)
    image_index: int = 0               # windows: which edition on the ISO
    label: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


LINUX_SECTION = r"""
#
# Pixel Cat: the cat's own VM - it signs in by itself, never locks, never asks.
#
echo '** Pixel Cat ...' | tee -a "${MY_LOGFILE}"
log_command_in_target /bin/sh -c 'mkdir -p /etc/gdm3 && printf "[daemon]\nAutomaticLoginEnable=true\nAutomaticLogin={user}\nWaylandEnable=false\n" > /etc/gdm3/custom.conf'
log_command_in_target /bin/sh -c 'printf "{user} ALL=(ALL) NOPASSWD:ALL\n" > /etc/sudoers.d/pixelcat && chmod 440 /etc/sudoers.d/pixelcat'
log_command_in_target /bin/sh -c 'mkdir -p /etc/dconf/profile /etc/dconf/db/local.d && printf "user-db:user\nsystem-db:local\n" > /etc/dconf/profile/user && printf "[org/gnome/desktop/session]\nidle-delay=uint32 0\n\n[org/gnome/desktop/screensaver]\nlock-enabled=false\n\n[org/gnome/desktop/lockdown]\ndisable-lock-screen=true\n\n[com/ubuntu/update-notifier]\nno-show-notifications=true\n" > /etc/dconf/db/local.d/00-pixelcat && (dconf update || true)'
log_command_in_target /bin/sh -c 'mkdir -p /home/{user}/.config && echo yes > /home/{user}/.config/gnome-initial-setup-done && chown -R {user}: /home/{user}/.config'
log_command_in_target /bin/sh -c 'sed -i "s/^Prompt=.*/Prompt=never/" /etc/update-manager/release-upgrades; rm -f /etc/xdg/autostart/update-notifier.desktop; true'

"""

WINDOWS_SECTION = r"""
rem
rem Pixel Cat: the cat's own VM - it signs in by itself, its folders, its agent.
rem
echo *** Pixel Cat >> %MY_LOG_FILE%
reg.exe ADD "HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon" /v AutoAdminLogon /t REG_SZ /d 1 /f >> %MY_LOG_FILE% 2>&1
reg.exe ADD "HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon" /v DefaultUserName /t REG_SZ /d {user} /f >> %MY_LOG_FILE% 2>&1
reg.exe ADD "HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon" /v DefaultPassword /t REG_SZ /d {password} /f >> %MY_LOG_FILE% 2>&1
reg.exe DELETE "HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon" /v AutoLogonCount /f >> %MY_LOG_FILE% 2>&1
reg.exe ADD "HKLM\SOFTWARE\Policies\Microsoft\Windows\Personalization" /v NoLockScreen /t REG_DWORD /d 1 /f >> %MY_LOG_FILE% 2>&1
powercfg.exe /change standby-timeout-ac 0 >> %MY_LOG_FILE% 2>&1
powercfg.exe /change monitor-timeout-ac 0 >> %MY_LOG_FILE% 2>&1
powercfg.exe /hibernate off >> %MY_LOG_FILE% 2>&1
mklink /D C:\PixelCat \\VBoxSvr\{program} >> %MY_LOG_FILE% 2>&1
mklink /D C:\CatLink \\VBoxSvr\{link} >> %MY_LOG_FILE% 2>&1
mklink /D C:\Cat \\VBoxSvr\{space} >> %MY_LOG_FILE% 2>&1
mklink /D C:\Workspace \\VBoxSvr\{workspace} >> %MY_LOG_FILE% 2>&1
mkdir C:\ProgramData\PixelCat >> %MY_LOG_FILE% 2>&1
echo while (-not ((Test-Path 'C:\PixelCat\PixelCat.exe') -and (Test-Path 'C:\CatLink\inbox.json'))) { Start-Sleep -Seconds 2 } > C:\ProgramData\PixelCat\agent.ps1
echo Start-Process 'C:\PixelCat\PixelCat.exe' -ArgumentList '--vm-agent','C:\CatLink' >> C:\ProgramData\PixelCat\agent.ps1
schtasks.exe /Create /F /TN PixelCatAgent /SC ONLOGON /RU {user} /IT /RL HIGHEST /TR "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File C:\ProgramData\PixelCat\agent.ps1" >> %MY_LOG_FILE% 2>&1
schtasks.exe /Run /TN PixelCatAgent >> %MY_LOG_FILE% 2>&1

"""


def post_install_template(cli: VBoxCli, kind: str, password: str) -> str:
    """VirtualBox's own first-start script for this system, with Pixel Cat's section in it."""
    tdir = cli.templates()
    if tdir is None:
        raise VBoxError("VirtualBox's install templates are missing - reinstall VirtualBox")
    if kind == "windows":
        text = (tdir / "win_postinstall.cmd").read_bytes().decode("utf-8", errors="replace")   # (keeps its CRLF)
        ours = WINDOWS_SECTION
        for k, v in (("user", USER), ("password", password), ("program", SHARE_PROGRAM), ("link", SHARE_LINK),
                     ("space", SHARE_SPACE), ("workspace", SHARE_WORKSPACE)):
            ours = ours.replace("{" + k + "}", v)
        found = re.search(r"@@VBOX_COND_HAS_POST_INSTALL_COMMAND@@", text)
    else:
        text = (tdir / "ubuntu_postinstall.sh").read_bytes().decode("utf-8", errors="replace")
        ours = LINUX_SECTION.replace("{user}", USER)
        found = re.search(r"#\r?\n# Unmount the cdrom", text) or re.search(r"#\r?\n# Log footer", text)
    if found is None:
        raise VBoxError("VirtualBox's first-start script looks different than expected - update Pixel Cat")
    if "\r\n" in text:                                 # (its own line ends - cmd needs CRLF)
        ours = ours.replace("\n", "\r\n")
    return text[:found.start()] + ours + text[found.start():]


def answer_file_template(cli: VBoxCli, key: str) -> str:
    """Windows: VirtualBox's answer file with the user's own key in it (written next to the VM only for the
    install - never on a command line)."""
    from xml.sax.saxutils import escape

    tdir = cli.templates()
    assert tdir is not None
    text = (tdir / "win_nt6_unattended.xml").read_bytes().decode("utf-8", errors="replace")
    if "@@VBOX_INSERT_PRODUCT_KEY_ELEMENT@@" not in text:
        raise VBoxError("VirtualBox's Windows answer file looks different than expected - update Pixel Cat")
    return text.replace("@@VBOX_INSERT_PRODUCT_KEY_ELEMENT@@", escape(key))


def create_vm(cli: VBoxCli, plan: Plan, password: str, base: Path, progress: Callable[[str], None]) -> VmInfo:
    """Create and register the VM, then start VirtualBox's unattended install in it (headless - the setup
    runs on by itself; the caller watches it)."""
    name = vm_name()
    if cli.exists(name):
        raise VBoxError(f"VirtualBox already has a VM called '{name}'")
    base.mkdir(parents=True, exist_ok=True)
    progress("Creating my VM in VirtualBox…")
    try:
        detected = cli.detect(plan.iso)
    except VBoxError as exc:
        log.warning("vbox: detect: %s", exc)
        detected = {}
    win = plan.os == "windows"
    ostype = detected.get("ostype") or ("Windows11_64" if win else "Ubuntu_64")
    cli.run("createvm", "--name", name, "--ostype", ostype, "--basefolder", str(base), "--register", "--default",
            timeout=120)
    info = cli.info(name)
    uuid = info.get("UUID", "")
    folder = Path(info.get("CfgFile", str(base / name / f"{name}.vbox"))).parent
    vmi = VmInfo(name, plan.os, uuid, time.time(), False, "installing", "", plan.label)
    try:
        args = ["--memory", str(plan.memory_mb), "--cpus", str(plan.cpus), "--vram", "128",
                "--graphicscontroller", "vboxsvga" if win else "vmsvga", "--mouse", "usbtablet", "--usbohci", "on",
                "--audio-enabled", "off", "--clipboard-mode", "disabled", "--drag-and-drop", "disabled",
                "--vrde", "off", "--nic1", "nat" if plan.network else "none",
                "--boot1", "disk", "--boot2", "dvd", "--boot3", "none", "--boot4", "none"]
        if plan.network:
            args += NAT_DNS
        if win:
            args += ["--firmware", "efi", "--tpm-type", "2.0"]
        cli.modify(name, *args)
        disk = folder / "disk.vdi"
        cli.run("createmedium", "disk", "--filename", str(disk), "--size",
                str((WINDOWS_DISK_GB if win else LINUX_DISK_GB) * 1024), "--format", "VDI", timeout=300)
        ctl = "SATA"                                       # (VirtualBox's default controller for both systems)
        if ctl not in {v for k, v in cli.info(name).items() if k.startswith("storagecontrollername")}:
            cli.run("storagectl", name, "--name", ctl, "--add", "sata", "--controller", "IntelAhci", "--bootable",
                    "on", timeout=60)
        cli.run("storagectl", name, "--name", ctl, "--portcount", "4", timeout=60)
        cli.run("storageattach", name, "--storagectl", ctl, "--port", "0", "--device", "0", "--type", "hdd",
                "--medium", str(disk), timeout=60)
        post = folder / ("pixelcat-postinstall.cmd" if win else "pixelcat-postinstall.sh")
        post.write_text(post_install_template(cli, plan.os, password), encoding="utf-8", newline="")
        pw = folder / "pixelcat-pw.tmp"
        pw.write_text(password, encoding="utf-8")
        answer = folder / "pixelcat-answer.xml"
        cmd = ["unattended", "install", name, f"--iso={plan.iso}", f"--user={USER}", f"--user-password-file={pw}",
               "--full-user-name=Pixel Cat", "--install-additions", f"--post-install-template={post}",
               "--hostname=pixelcat-vm.local", "--start-vm=headless"]
        if win:
            cmd += [f"--admin-password-file={pw}"]
            if plan.key:
                answer.write_text(answer_file_template(cli, plan.key), encoding="utf-8", newline="")
                cmd.append(f"--script-template={answer}")
            if plan.image_index:
                cmd.append(f"--image-index={plan.image_index}")
        else:
            cmd += ["--locale=en_US", "--country=US"]
        progress(f"Installing {vmi.os_label} in my VM - it runs by itself in the background…")
        try:
            cli.run(*cmd, timeout=600)
        finally:
            for f in (pw, answer, post):
                f.unlink(missing_ok=True)
    except Exception:
        destroy(cli, uuid or name)
        raise
    return vmi


def forget_media(cli: VBoxCli, folder: Path) -> None:
    """VirtualBox forgets the disks and install images it still lists from ``folder`` (a deleted VM's - also
    ones left "inaccessible" when a VM was cut off mid-operation).  Children first, so it's tried twice."""
    root = str(folder.resolve()).lower().replace("/", "\\")
    for _ in range(2):
        for kind, listing in (("disk", "hdds"), ("dvd", "dvds")):
            out = cli.run("list", listing, timeout=120, check=False)
            for m in re.finditer(r"^UUID:\s*(\S+)\s*$.*?^Location:\s*(.+?)\s*$", out, re.M | re.S):
                loc = m.group(2).strip().lower().replace("/", "\\")
                if loc.startswith(root + "\\"):
                    cli.run("closemedium", kind, m.group(1), timeout=120, check=False)


def destroy(cli: VBoxCli, vm: str, inside: Path | None = None) -> None:
    """Remove a VM for good - with VirtualBox's install files next to it (they hold the VM account's password and
    the Windows key), which ``unregistervm --delete`` leaves behind.  ``inside``: the cat's own VM folder - a VM in
    it whose files VirtualBox couldn't delete is unregistered and its folder removed anyway."""
    import shutil

    info = cli.info(vm) if vm else {}
    folder = Path(info["CfgFile"]).parent if info.get("CfgFile") else None
    if info:
        cli.run("controlvm", vm, "poweroff", timeout=60, check=False)
        time.sleep(2)
        try:
            cli.delete(vm)
        except VBoxError as exc:
            log.warning("vbox: delete %s: %s - unregistering it", vm, exc)
            cli.run("unregistervm", vm, timeout=120, check=False)       # (the name is free again)
    if folder is None or not folder.is_dir():
        return
    if inside is not None and inside.resolve() in folder.resolve().parents:
        forget_media(cli, folder)
        shutil.rmtree(folder, ignore_errors=True)
        return
    for p in list(folder.glob("Unattended-*")) + list(folder.glob("pixelcat-*")):
        if p.suffix.lower() in (".iso", ".viso"):
            cli.run("closemedium", "dvd", str(p), timeout=60, check=False)
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)
    try:
        folder.rmdir()                                   # (only when nothing else is left in it)
    except OSError:
        pass


def clean_after_setup(cli: VBoxCli, vm: str) -> None:
    """The install media and VirtualBox's answer files (they hold the account's password and the Windows
    key) are removed once the VM is set up."""
    cli.eject(vm)
    info = cli.info(vm)
    cfg = info.get("CfgFile")
    if not cfg:
        return
    folder = Path(cfg).parent
    for p in folder.glob("Unattended-*"):
        try:
            cli.run("closemedium", "dvd", str(p), timeout=60, check=False)
            if p.is_dir():
                import shutil

                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink(missing_ok=True)
        except OSError:
            pass
