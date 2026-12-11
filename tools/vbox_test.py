"""The cat's VirtualBox VM (developer tool) - no model; VirtualBox only with --live.

Offline (any time, no VM, no windows): a stand-in VirtualBox (VBoxManage + the COM console) - so the VM
manager, the Linux "hands", the file tools on the shared folders, installs, the Paint -> another app
notice, the setup flow, saving / waking / repairs and the Windows VM's agent (the REAL agent:
main.py --vm-agent <link> --vm-dry) are checked without a real VM.  Also: the parsers (ubuntu.com's and
virtualbox.org's checksum lists, keys, paths), Pixel Cat's section in VirtualBox's first-start scripts,
the prompt, the tools (tell_user, vm_install) and that installing VirtualBox never asks for admin rights
in a test run.

--live: the real VirtualBox on this PC with a throwaway VM (TinyCore Linux, 23 MB, its checksum
checked; in build\\vboxtest, deleted afterwards - your own VMs are never touched): headless start (no
window), pictures of its screen, its keyboard, shared folders, saving and waking, VirtualBox's own
window opened minimized and closed again (the VM runs on), power off.
Data in build\\vboxtest (APPDATA/LOCALAPPDATA redirected).
Usage:  python tools/vbox_test.py [--live]
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TEST = ROOT / "build" / "vboxtest"
LIVE = "--live" in sys.argv
for sub in ("roaming", "local", "work", "guest"):
    shutil.rmtree(TEST / sub, ignore_errors=True)
TEST.mkdir(parents=True, exist_ok=True)
os.environ["APPDATA"] = str(TEST / "roaming")
os.environ["LOCALAPPDATA"] = str(TEST / "local")
os.environ["PIXELCAT_INSTANCE"] = "vboxtest"
os.environ["PIXELCAT_NO_ADMIN"] = "1"               # (never Windows' admin prompt on this PC)
os.environ["NO_PROXY"] = "127.0.0.1,localhost"
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QColor, QImage, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

PY = sys.executable
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, info: str = "") -> None:
    results.append((name, ok, info))
    print(("PASS " if ok else "FAIL ") + name + (f"  ({info})" if info else ""), flush=True)


def wait_for(cond, timeout: float = 20.0, step: float = 0.1) -> bool:  # type: ignore[no-untyped-def]
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(step)
    return bool(cond())


def png(w: int = 1600, h: int = 900, color: tuple[int, int, int] = (40, 90, 160), text: str = "") -> bytes:
    from PySide6.QtCore import QBuffer, QIODevice

    img = QImage(w, h, QImage.Format.Format_RGB32)
    img.fill(QColor(*color))
    if text:
        p = QPainter(img)
        p.setPen(QColor(255, 255, 255))
        p.drawText(img.rect(), Qt.AlignmentFlag.AlignCenter, text)
        p.end()
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    return bytes(buf.data())


# ------------------------------------------------------------------ the stand-ins
class FakeCli:
    """VBoxManage's stand-in: a VM with a state, shared folders and guest properties."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        self.exe: Path | None = folder / "VBoxManage.exe"
        self.vms: dict[str, dict[str, str]] = {}
        self.snaps: dict[str, list[str]] = {}
        self.shares: dict[str, tuple[str, bool, str | None]] = {}
        self.props: dict[str, str] = {}
        self.calls: list[tuple[str, ...]] = []
        self.on_start = None
        self.fail_start = 0
        self._n = 0

    def _vm(self, vm: str) -> dict[str, str] | None:
        return next((v for k, v in self.vms.items() if vm in (k, v.get("UUID"))), None)

    def run(self, *args: str, timeout: float = 120.0, check: bool = True) -> str:
        self.calls.append(tuple(args))
        if args[:2] == ("list", "hostinfo"):
            return "Processor supports HW virtualization: yes\n"
        if len(args) > 2 and args[0] == "controlvm" and args[2] == "poweroff":
            v = self._vm(args[1])
            if v:
                v["VMState"] = "poweroff"
        return ""

    def version(self) -> str:
        return "7.2.22r175245"

    def info(self, vm: str) -> dict[str, str]:
        return dict(self._vm(vm) or {})

    def exists(self, vm: str) -> bool:
        return self._vm(vm) is not None

    def state(self, vm: str) -> str:
        v = self._vm(vm)
        return v["VMState"] if v else ""

    def add(self, name: str, state: str = "saved") -> dict[str, str]:
        self._n += 1
        v = {"name": name, "UUID": f"11111111-2222-3333-4444-{self._n:012d}", "VMState": state, "memory": "16384",
             "cpus": "6", "CfgFile": str(self.folder / name / f"{name}.vbox")}
        self.vms[name] = v
        return v

    def snapshots(self, vm: str) -> list[str]:
        v = self._vm(vm)
        return list(self.snaps.get(v["UUID"], [])) if v else []

    def snapshot(self, vm: str, name: str) -> None:
        self.calls.append(("snapshot", vm, name))
        self.snaps.setdefault(self._vm(vm)["UUID"], []).append(name)

    def clone(self, vm: str, snapshot: str, name: str, folder: Path) -> str:
        from pixelcat.vm.vbox import VBoxError

        base = self._vm(vm)
        if base is None or snapshot not in self.snaps.get(base["UUID"], []):
            raise VBoxError("(test) no such snapshot")
        self.calls.append(("clonevm", vm, name))
        c = self.add(name, "saved")                        # (a live snapshot: the copy starts right there)
        c.update(memory=base["memory"], cpus=base["cpus"], base=base["UUID"])
        return c["UUID"]

    def discard_state(self, vm: str) -> None:
        self.calls.append(("discardstate", vm))
        self._vm(vm)["VMState"] = "poweroff"

    def start(self, vm: str) -> None:
        from pixelcat.vm.vbox import VBoxError

        self.calls.append(("startvm", vm))
        if self.fail_start:
            self.fail_start -= 1
            raise VBoxError("(test) it doesn't start")
        self._vm(vm)["VMState"] = "running"
        if self.on_start:
            self.on_start()

    def save(self, vm: str) -> None:
        self.calls.append(("savestate", vm))
        self._vm(vm)["VMState"] = "saved"

    def acpi(self, vm: str) -> None:
        self.calls.append(("acpi", vm))
        self._vm(vm)["VMState"] = "poweroff"

    def poweroff(self, vm: str) -> None:
        self.calls.append(("poweroff", vm))
        self._vm(vm)["VMState"] = "poweroff"

    def reset(self, vm: str) -> None:
        self.calls.append(("reset", vm))

    def resume(self, vm: str) -> None:
        self._vm(vm)["VMState"] = "running"

    def modify(self, vm: str, *args: str) -> None:
        self.calls.append(("modifyvm", vm) + args)
        v = self._vm(vm)
        for key in ("memory", "cpus"):
            if f"--{key}" in args and v is not None:
                v[key] = args[args.index(f"--{key}") + 1]

    def share(self, vm: str, name: str, host: Path, readonly: bool, mount: str | None = None) -> None:
        self.calls.append(("share", name))
        self.shares[name] = (str(host), readonly, mount)

    def unshare(self, vm: str, name: str) -> None:
        self.shares.pop(name, None)

    def set_prop(self, vm: str, key: str, value: str) -> None:
        self.props[key] = value

    def prop(self, vm: str, key: str) -> str | None:
        return self.props.get(key)

    def video_hint(self, vm: str, w: int, h: int) -> None:
        pass

    def eject(self, vm: str) -> None:
        self.calls.append(("eject", vm))

    def delete(self, vm: str) -> None:
        self.calls.append(("delete", vm))
        self.vms = {k: v for k, v in self.vms.items() if vm not in (k, v.get("UUID"))}

    def gui_exe(self) -> Path | None:
        return None

    def templates(self) -> Path:
        return self.folder / "UnattendedTemplates"

    def detect(self, iso: Path) -> dict:
        return {"ostype": "Windows11_64", "version": "10.0", "images": [(1, "Windows 11 Home"), (6, "Windows 11 Pro")]}


class FakeConsole:
    """The COM console's stand-in: a screen, a mouse and a keyboard that only remember what they got, and
    programs 'inside' that answer like Ubuntu would."""

    def __init__(self, vm: str = "") -> None:
        self.vm = vm
        self.mouse_events: list[tuple[int, int, int, int, int]] = []
        self.codes: list[int] = []
        self.runs: list[tuple[str, list[str], float]] = []
        self.level = 3
        self.screen = png(text="Ubuntu desktop")
        self.apps = ["firefox_firefox.desktop", "org.gnome.TextEditor.desktop", "org.gnome.Nautilus.desktop"]
        self.install_exit = 0
        self.fail = False

    def screenshot(self) -> tuple[bytes, int, int]:
        from pixelcat.vm.vbox import VBoxError

        if self.fail:
            raise VBoxError("(test) the VM doesn't answer")
        return self.screen, 1600, 900

    def size(self) -> tuple[int, int]:
        return 1600, 900

    def mouse(self, x: int, y: int, buttons: int = 0, dz: int = 0, dw: int = 0) -> None:
        self.mouse_events.append((x, y, buttons, dz, dw))

    def scancodes(self, codes: list[int]) -> None:
        self.codes += codes

    def release_keys(self) -> None:
        pass

    def additions(self) -> int:
        return self.level

    def desktop_up(self, user: str = "") -> bool:
        return self.level >= 3

    def video_hint(self, w: int, h: int) -> None:
        pass

    def close(self) -> None:
        pass

    def run(self, user: str, password: str, exe: str, args: list[str], env=None, wait_s: float = 0.0,
            cwd: str = "", cancel=None) -> dict:
        self.runs.append((exe, list(args), wait_s))
        joined = " ".join(args)
        if exe.endswith("bash") and "ls /usr/share/applications" in joined:
            return {"started": True, "exit": 0, "output": "\n".join(self.apps)}
        if exe.endswith("bash") and "apt-get install" in joined:
            if self.install_exit == 0:
                pkg = joined.split("install -y -q ", 1)[1].split()[0]
                self.apps.append({"drawing": "com.github.maoschanz.drawing"}.get(pkg, pkg) + ".desktop")
            return {"started": True, "exit": self.install_exit, "output": "Setting up drawing ..."}
        if wait_s > 0:
            return {"started": True, "exit": 0, "output": "done"}
        return {"started": True, "pid": 1234}


class Server(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = b"#!/bin/sh\necho hi\n" if self.path.endswith(".sh") else b"hello from the web\n"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a) -> None:  # type: ignore[no-untyped-def]
        pass


def hw() -> SimpleNamespace:
    return SimpleNamespace(ram_gb=64.0, cores=20, disk_free_gb=400.0, gpus=["test"], name="test")


# ------------------------------------------------------------------ checks without VirtualBox
def parsers() -> None:
    from pixelcat.vm import vbox, vboxhands as vh

    sums = ("faab *ubuntu-24.04.3-desktop-amd64.iso\n" + "a" * 64 + " *ubuntu-24.04.3-desktop-amd64.iso\n"
            + "b" * 64 + " *ubuntu-24.04.5.1-desktop-amd64.iso\n" + "c" * 64 + " *ubuntu-24.04.5-live-server-amd64.iso\n")
    name, url, sha = vbox.pick_ubuntu(sums)
    check("ubuntu: the newest desktop ISO from ubuntu.com's checksum list", name == "ubuntu-24.04.5.1-desktop-amd64.iso"
          and sha == "b" * 64 and url.startswith("https://releases.ubuntu.com/"), name)
    inst = vbox.pick_installer("d" * 64 + " *VirtualBox-7.2.22-175245-Win.exe\n" + "e" * 64 +
                               " *VirtualBox-7.2.22-175245-OSX.dmg\n", "7.2.22")
    check("virtualbox.org: the Windows installer and its checksum", inst == ("VirtualBox-7.2.22-175245-Win.exe", "d" * 64))
    check("keys: a Windows key's form", bool(vbox.KEY_RE.match("ABCDE-12345-FGHIJ-67890-KLMNO"))
          and not vbox.KEY_RE.match("ABCDE-12345"))
    check("versions: 7.0 or newer", vbox.VBoxAvailability(True, "7.2.22r1").version_ok
          and not vbox.VBoxAvailability(True, "6.1.50").version_ok)
    ok = (vh.guest_path(r"C:\Cat\files\a.txt") == "/home/cat/Cat/files/a.txt"
          and vh.guest_path(r"c:/workspace") == "/home/cat/Workspace" and vh.guest_path("result/x.png") ==
          "/home/cat/Cat/result/x.png" and vh.guest_path("~/Cat/x") == "/home/cat/Cat/x")
    check("paths: the AI's VM paths -> the Linux VM's", ok)
    press, release = vh.combo_codes(["ctrl", "shift", "t"])
    check("keys: ctrl+shift+t as scan codes (pressed, then let go backwards)",
          press == [0x1D, 0x2A, 0x14] and release == [0x94, 0xAA, 0x9D], f"{press} {release}")
    check("keys: arrows are extended keys, '?' brings its shift",
          vh.combo_codes(["up"])[0] == [0xE0, 0x48] and vh.combo_codes([vh.key_name("?")])[0] == [0x2A, 0x35])
    check("keys: 'down down enter' and 'ctrl++'", vh.parse_keys("down down enter") == [["down"], ["down"], ["enter"]]
          and vh.parse_keys("ctrl++") == [["ctrl", "+"]])
    check("typing: 'A' = shift + a; a line break = enter", vh.text_codes("A") == [0x2A, 0x1E, 0x9E, 0xAA]
          and vh.text_codes("\n") == [0x1C, 0x9C])
    check("typing: 'ü' goes through GTK's unicode entry", vh.text_codes("ü") is None
          and vh.unicode_codes("ü")[:3] == [0x1D, 0x2A, 0x16])


def templates() -> None:
    from pixelcat.vm import vbox

    cli = FakeCli(TEST / "work" / "fakevbox")
    t = cli.templates()
    t.mkdir(parents=True, exist_ok=True)
    (t / "ubuntu_postinstall.sh").write_text("#!/bin/bash\nlog_command_in_target true\n#\n# Unmount the cdrom if we "
                                             "bound it\n#\n# Log footer\n", encoding="utf-8")
    (t / "win_postinstall.cmd").write_bytes(b"@echo off\r\nrem\r\n@@VBOX_COND_HAS_POST_INSTALL_COMMAND@@\r\n"
                                            b"@@VBOX_INSERT_POST_INSTALL_COMMAND@@\r\n@@VBOX_COND_END@@\r\n")
    (t / "win_nt6_unattended.xml").write_text("<Key>@@VBOX_INSERT_PRODUCT_KEY_ELEMENT@@</Key>", encoding="utf-8")
    lin = vbox.post_install_template(cli, "linux", "pw123")
    check("first start (Linux): signs in by itself, no lock screen, sudo, before VirtualBox's clean-up",
          "AutomaticLogin=cat" in lin and "lock-enabled=false" in lin and "NOPASSWD" in lin
          and lin.index("Pixel Cat") < lin.index("# Unmount the cdrom") and "pw123" not in lin)
    win = vbox.post_install_template(cli, "windows", "pw123")
    check("first start (Windows): auto logon, the folders as C:\\Cat..., the agent at logon - Windows line ends",
          "AutoAdminLogon" in win and r"mklink /D C:\Cat \\VBoxSvr\PixelCatSpace" in win and "PixelCatAgent" in win
          and "\r\n" in win and "\n" not in win.replace("\r\n", "") and "{" + "user}" not in win
          and win.index("Pixel Cat") < win.index("@@VBOX_COND_HAS_POST_INSTALL_COMMAND@@"))
    check("answer file: the user's own key in the file (never a command line)",
          "<Key>ABCDE-12345-FGHIJ-67890-KLMNO</Key>" in vbox.answer_file_template(cli, "ABCDE-12345-FGHIJ-67890-KLMNO"))
    real = vbox.VBoxCli()
    if real.templates() is not None and real.templates().is_dir():
        try:
            a, b = vbox.post_install_template(real, "linux", "x"), vbox.post_install_template(real, "windows", "x")
            check("first start: works with this PC's real VirtualBox templates", "Pixel Cat" in a and "Pixel Cat" in b)
        except vbox.VBoxError as exc:
            check("first start: works with this PC's real VirtualBox templates", False, str(exc))


def availability_and_install() -> None:
    from pixelcat.llm.external import Credentials
    from pixelcat.vm import vbox

    kd = TEST / "work" / "keys"
    kd.mkdir(parents=True, exist_ok=True)
    a, b = Credentials(kd), Credentials(kd)
    a.get("x")
    b.get("x")
    a.set("vm:test", "pw")
    b.set("chatgpt", "token")
    check("keys.dat: two parts of the app writing it never lose each other's secrets",
          Credentials(kd).get("vm:test") == "pw" and Credentials(kd).get("chatgpt") == "token")
    cli = FakeCli(TEST / "work" / "destroy")
    v = cli.add("half-made", "running")
    folder = Path(v["CfgFile"]).parent
    (folder / "Unattended-abc-aux-iso").mkdir(parents=True, exist_ok=True)
    (folder / "Unattended-abc-aux-iso" / "autounattend.xml").write_text("<Key>KEY</Key>", encoding="utf-8")
    (folder / "Unattended-abc-vboxpostinstall.sh").write_text("password", encoding="utf-8")
    vbox.destroy(cli, v["UUID"])
    check("a failed setup: the half-made VM AND VirtualBox's install files (password, key) are removed",
          not cli.exists(v["UUID"]) and not folder.exists(), str(list(folder.glob("*")) if folder.exists() else ""))

    class StuckCli(FakeCli):                               # VirtualBox can't delete the VM's disks ("inaccessible")
        def delete(self, vm: str) -> None:
            raise vbox.VBoxError("Machine delete failed")

        def run(self, *args: str, timeout: float = 120.0, check: bool = True) -> str:
            out = super().run(*args, timeout=timeout, check=check)
            if args[0] == "unregistervm":
                FakeCli.delete(self, args[1])
            if args[:2] == ("list", "hdds"):
                return "".join(f"UUID:           {u}\nParent UUID:    base\nState:          inaccessible\n"
                               f"Location:       {loc}\n\n" for u, loc in (("d-ours", mine / "disk.vdi"),
                                                                           ("d-user", self.folder / "ubuntu.vdi")))
            return out

    stuck = StuckCli(TEST / "work" / "stuck")
    v = stuck.add("Pixel Cat VM")
    v["CfgFile"] = str(TEST / "work" / "stuck" / "vbox" / "Pixel Cat VM" / "Pixel Cat VM.vbox")
    mine = Path(v["CfgFile"]).parent
    mine.mkdir(parents=True, exist_ok=True)
    (mine / "disk.vdi").write_bytes(b"x")
    vbox.destroy(stuck, v["UUID"], inside=TEST / "work" / "stuck" / "vbox")
    closed = [c[2] for c in stuck.calls if c[0] == "closemedium"]
    check("delete VirtualBox refuses: the cat's own VM is unregistered, its folder and disks forgotten - nothing else",
          not stuck.exists(v["UUID"]) and not mine.exists() and "d-ours" in closed and "d-user" not in closed,
          str(closed))
    empty = TEST / "work" / "novbox"
    empty.mkdir(parents=True, exist_ok=True)
    os.environ["PIXELCAT_VBOX_DIR"] = str(empty)
    try:
        a = vbox.check(root=TEST / "work" / "noroot")
        check("no VirtualBox: says so, and that the cat installs it", not a.installed and not a.ready
              and "install it for you" in a.problem(), a.problem()[:80])
        ok, msg = vbox.install_virtualbox(TEST / "work" / "inst", lambda t: None)
        check("installing VirtualBox: never an admin prompt in a test run", not ok and "test run" in msg, msg)
    finally:
        os.environ.pop("PIXELCAT_VBOX_DIR", None)
    from pixelcat.vm.guest import in_cat_vbox

    t = time.monotonic()
    check("the agent: not the cat's VirtualBox VM on this PC (no token) - refuses",
          not in_cat_vbox(TEST / "work", tries=1) and time.monotonic() - t < 25)


# ------------------------------------------------------------------ the manager with a stand-in VirtualBox
def manager_linux(app: QApplication) -> None:
    from pixelcat.llm.external import MemoryCredentials
    from pixelcat.settings import load_config
    from pixelcat.vm import vbox
    from pixelcat.vm.manager import VmError
    from pixelcat.vm.vboxmanager import VBoxManager

    cfg = load_config()
    cfg.vm.enabled = True
    root = TEST / "work" / "vm"
    cli = FakeCli(TEST / "work" / "vbox")
    con = FakeConsole()
    news: list[tuple[str, str]] = []
    creds = MemoryCredentials({})
    VBoxManager.settle_s = 0.0
    mgr = VBoxManager(cfg, lambda k, t: news.append((k, t)), cli=cli, creds=creds, hw=hw, root=root,
                      console_factory=lambda vid: con)

    # setup: Ubuntu "downloaded", VirtualBox's install "done" when the desktop comes up
    vbox_real = (vbox.ubuntu_release, vbox.fetch, vbox.create_vm, vbox.clean_after_setup)
    fetched: list[str] = []
    made: list[vbox.Plan] = []

    def fake_create(c, plan, password, base, progress):  # type: ignore[no-untyped-def]
        made.append(plan)
        v = cli.add(vbox.vm_name(), "running")
        return vbox.VmInfo(vbox.vm_name(), plan.os, v["UUID"], time.time(), False, "installing", "", plan.label)

    vbox.ubuntu_release = lambda: ("ubuntu-24.04.5.1-desktop-amd64.iso", "https://example/ubuntu.iso", "f" * 64)
    vbox.fetch = lambda url, dest, sha="", progress=None, cancel=None: (fetched.append(url), dest.parent.mkdir(
        parents=True, exist_ok=True), dest.write_bytes(b"iso"))[-1] and dest
    vbox.create_vm = fake_create
    vbox.clean_after_setup = lambda c, vm: c.calls.append(("clean", vm))
    try:
        con.level = 0
        mgr.live(True)                                      # (the chat shows the live picture before there's a VM)
        th = threading.Thread(target=mgr.setup, args=("linux",), daemon=True)
        th.start()
        wait_for(lambda: mgr.state == "setup" and made, 10)
        check("setup: the VM is being set up (the AI works on the PC meanwhile)", mgr.state == "setup"
              and fetched == ["https://example/ubuntu.iso"] and made and made[0].os == "linux"
              and made[0].memory_mb >= 4096 and made[0].cpus >= 2, f"{mgr.state} {mgr.note}")
        check("setup: the live picture starts as soon as the VM is there", wait_for(lambda: mgr.frame() is not None, 5))
        mgr.live(False)
        mgr.stop()
        check("setup: 'stop' meanwhile doesn't break the install (only 'Stop setting it up' ends it)",
              mgr.state == "setup" and th.is_alive() and cli.state(made and vbox.vm_name()) == "running", mgr.state)
        try:
            mgr.ensure("x", None)
            check("setup: using the VM meanwhile says it's being set up", False)
        except VmError as exc:
            check("setup: using the VM meanwhile says it's being set up", "being set up" in str(exc), str(exc))
        con.level = 3                                       # (Ubuntu's desktop is up: done)
        th.join(30)
        info = vbox.load_info(root)
        base = info.uuid if info else ""
        ok = (info is not None and info.ready and info.label.startswith("Ubuntu 24.04") and mgr.state == "off"
              and ("clean", base) in cli.calls and ("snapshot", base, vbox.BASE_SNAPSHOT) in cli.calls
              and cli.calls.index(("clean", base)) < cli.calls.index(("snapshot", base, vbox.BASE_SNAPSHOT))
              and cli.state(base) == "poweroff" and any(k == "setup_done" and "ONCE" in t for k, t in news)
              and not (root / "iso").exists())
        check("setup: done ONCE - install media out, then the master copy (a snapshot of it running), switched off, "
              "the ISO deleted, the user told", ok, f"{info} {news[-1:]}")
        pw = creds.get("vm:" + vbox.vm_name())
        check("setup: the VM account's password only in keys.dat (not in vbox.json)", bool(pw)
              and pw not in (root / "vbox.json").read_text(encoding="utf-8"))
    finally:
        vbox.ubuntu_release, vbox.fetch, vbox.create_vm, vbox.clean_after_setup = vbox_real

    avail = mgr.availability(fresh=True)
    check("availability: VirtualBox + a set-up VM = ready", avail.ready, avail.problem())
    space = mgr.spaces.create("Chat one")
    ws = TEST / "work" / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "readme.md").write_text("the user's file", encoding="utf-8")
    news.clear()
    t0 = time.monotonic()
    mgr.ensure(space.id, ws)
    copy1 = mgr._id()
    ok = (mgr.state == "ready" and copy1 != base and cli.state(copy1) == "running"
          and cli.info(copy1).get("base") == base and ("clonevm", base, f"{vbox.vm_name()} - {space.id}") in cli.calls
          and vbox.load_info(root).clones[space.id]["uuid"] == copy1 and not any(c[0] == "startvm" and c[1] == base
                                                                               for c in cli.calls))
    check("a chat needs the VM: its OWN linked copy of the master copy - no download, no setup, the master never runs",
          ok, f"{mgr.state} {copy1} {time.monotonic() - t0:.1f} s")
    ok = (cli.shares.get("PixelCatSpace", ("",))[0] == str(mgr.spaces.folder(space.id))
          and cli.shares["PixelCatSpace"][2] == "/home/cat/Cat" and cli.shares.get("PixelCatWorkspace", ("", False))[1]
          is True and "PixelCatLink" not in cli.shares and not any(c[0] == "discardstate" for c in cli.calls))
    check("...it starts right where the master copy was (no fresh boot); VM space + workspace (read-only) shared", ok,
          str(cli.shares))
    check("...the user is told (its own copy, in seconds, no window)", any("its own copy" in t for _k, t in news)
          and any(k == "ready" for k, _ in news), str(news))

    # the hands
    def tool(tool_name: str, **a):  # type: ignore[no-untyped-def]
        return mgr.tool(tool_name, a)

    r = tool("look_at_screen")
    check("look: a picture of the VM's screen (1600x900, no element ids)", bool(r.get("images"))
          and "1600x900" in r.get("text", ""), r.get("text", "")[:80])
    con.mouse_events.clear()
    r = tool("click", x=200, y=100, _see=False)
    downs = [e for e in con.mouse_events if e[2] == 1]
    check("click: the VM's own mouse - moves there, presses and lets go", downs and downs[0][:2] == (200, 100)
          and con.mouse_events[-1][2] == 0 and "images" not in r, str(con.mouse_events[-3:]))
    r = tool("click", element=5)
    check("click: element ids don't exist there - it says to use x/y", "x and y" in r.get("error", ""))
    con.codes.clear()
    r = tool("type_text", text="Hi!\n")
    check("type: US key presses ('H' with shift, '!' = shift+1, enter) + a fresh picture",
          con.codes[:4] == [0x2A, 0x23, 0xA3, 0xAA] and [0x2A, 0x02, 0x82, 0xAA] == con.codes[6:10]
          and con.codes[-2:] == [0x1C, 0x9C] and bool(r.get("images")), str(con.codes))
    con.mouse_events.clear()
    tool("scroll", direction="down", amount=3, x=10, y=10)
    check("scroll: the wheel turns 3 steps down there", [e[3] for e in con.mouse_events if e[3]] == [1, 1, 1])
    r = tool("replace_text", old="a", new="b")
    check("replace_text: not there - it says what to do instead", "edit_file" in r.get("error", ""))

    # apps: Paint -> another app, or install one (the user is told)
    r = tool("open_app", name="paint")
    check("open_app paint, no drawing app there: don't give up - vm_install one", "vm_install" in r.get("error", "")
          and r.get("missing", {}).get("package") == "drawing", r.get("error", "")[:120])
    res = mgr.call("install", {"package": "drawing", "source": "apt"})
    apt = [x for x in con.runs if "apt-get install" in " ".join(x[1])]
    check("vm_install: apt in the VM (updated once, sudo without asking, waits for it)", res.get("ok") is True and apt
          and "apt-get update" in " ".join(apt[0][1]) and apt[0][2] > 60, str(res)[:120])
    r = tool("open_app", name="Paint")
    check("open_app paint: opens Drawing instead - with a note for the user", r.get("notice", "").startswith(
        "There's no Paint") and "Drawing" in r["notice"] and any("gtk-launch" in x[1] for x in con.runs
                                                                  if x[0].endswith("setsid")), r.get("notice", ""))
    res = mgr.call("install", {"package": "evil; rm -rf /", "source": "apt"})
    check("vm_install: only package names (no commands)", "isn't a package name" in res.get("error", ""))

    # files: on the shared folders, from the PC
    r = tool("write_file", path=r"C:\Cat\files\plan.md", content="# Plan\n")
    on_disk = mgr.spaces.folder(space.id) / "files" / "plan.md"
    check("write_file C:\\Cat\\...: lands in the VM space (= /home/cat/Cat), the answer says C:\\Cat",
          on_disk.read_text(encoding="utf-8") == "# Plan\n" and "C:\\Cat" in r.get("text", "")
          and str(mgr.spaces.root) not in r.get("text", ""), r.get("text", "")[:120] or r.get("error", ""))
    r = tool("read_file", path="~/Workspace/readme.md")
    check("read_file ~/Workspace/...: the workspace can be read", "the user's file" in r.get("text", ""),
          r.get("error", "")[:100])
    r = tool("write_file", path=r"C:\Workspace\new.txt", content="x")
    check("write_file C:\\Workspace: refused (read-only - vm_deliver brings work back)", "read-only" in r.get("error", "")
          and not (ws / "new.txt").exists())
    r = tool("read_file", path=r"C:\Cat\..\..\..\secret.txt")
    r2 = tool("read_file", path=r"C:\Users\someone\x.txt")
    check("files: nothing outside the VM's folders", "outside" in r.get("error", "") and "isn't in my VM" in
          r2.get("error", ""), f"{r.get('error')} | {r2.get('error')}")
    r = tool("git", command="status", folder=r"C:\Cat\files")
    check("git: runs inside the Linux VM (vm_run), never with the PC's git and logins", "vm_run" in r.get("error", ""))

    # downloads and programs
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        res = mgr.call("download", {"url": f"http://127.0.0.1:{srv.server_port}/tool.sh", "name": "tool.sh"})
    finally:
        srv.shutdown()
    got = mgr.spaces.folder(space.id) / "downloads" / "tool.sh"
    check("download: into the VM space's downloads, its checksum, a program -> running it asks",
          got.exists() and res.get("path") == "/home/cat/Cat/downloads/tool.sh" and res.get("executable")
          and res.get("sha256") == hashlib.sha256(got.read_bytes()).hexdigest() and res.get("signature") != "Valid",
          str(res)[:120])
    check("download: remembered under the VM's path (vm_run finds it)", mgr.download_key(r"C:\Cat\downloads\tool.sh")
          == mgr.download_key("/home/cat/Cat/downloads/tool.sh"))
    res = mgr.call("run", {"path": "/usr/bin/git", "args": ["--version"], "wait": 30})
    check("vm_run: a program inside, with its output", res.get("exit") == 0 and con.runs[-1][0] == "/usr/bin/git",
          str(res))

    # another chat: ITS OWN copy - the first chat's copy is saved (it continues later where it was)
    other = mgr.spaces.create("Chat two")
    news.clear()
    mgr.ensure(other.id, None)
    copy2 = mgr._id()
    ok = (mgr.state == "ready" and copy2 not in (copy1, base) and cli.state(copy1) == "saved"
          and cli.state(copy2) == "running" and cli.shares["PixelCatSpace"][0] == str(mgr.spaces.folder(other.id))
          and "PixelCatWorkspace" not in cli.shares and any(k == "switch" for k, _ in news))
    check("another chat: its OWN copy (the other chat's copy saved, the master copy untouched)", ok, str(news))
    acts = mgr.activity(50)
    check("activity: only this chat's copy's steps (for the summary)", acts == [], str(acts[-2:]))
    mgr.ensure(space.id, ws)
    check("back to the first chat: its own copy wakes up, with what it had", mgr._id() == copy1
          and cli.state(copy1) == "running" and cli.state(copy2) == "saved")
    acts = mgr.activity(50)
    check("...and its activity again", any(a.get("tool") == "install" for a in acts)
          and any(a.get("tool") == "click" for a in acts), str(acts[-3:]))
    mgr.ensure(other.id, None)

    # live picture
    mgr.live(True)
    ok = wait_for(lambda: mgr.frame() is not None, 5)
    mgr.live(False)
    check("live picture: from VirtualBox, as a JPEG", ok and mgr.frame()[0][:2] == b"\xff\xd8")

    # a crash: repaired
    news.clear()
    cli._vm(copy2)["VMState"] = "aborted"
    ok = wait_for(lambda: any(k == "recovered" for k, _ in news), 20)
    check("crash: the user is told, this chat's copy is restarted and back", ok and mgr.state == "ready"
          and mgr._id() == copy2 and news[0][0] == "recovering", str(news))
    # it won't start any more: broken, the user told
    news.clear()
    cli._vm(copy2)["VMState"] = "aborted"
    cli.fail_start = 5
    ok = wait_for(lambda: any(k == "broken" for k, _ in news), 30)
    check("broken: two restarts failed - the user is told (then the options)", ok and mgr.state == "broken",
          str(news[-1:]))
    mgr.reset_broken()
    cli.fail_start = 0

    # closing it: saved (it continues where it was)
    mgr.ensure(other.id, None)
    news.clear()
    mgr.stop()
    check("close: saved to disk, not shut down - the user told", cli.state(mgr._id()) == "saved" and mgr.state == "off"
          and any("continues right where it was" in t for _k, t in news), str(news))
    mgr.ensure(other.id, None)
    mgr.shutdown()
    check("restart for new settings: a real shutdown", cli.state(mgr._id()) == "poweroff")
    cli.calls.clear()
    mgr.ensure(other.id, None)
    mods = [c for c in cli.calls if c[0] == "modifyvm"]
    check("start after a shutdown: memory, cores, network, clipboard set first", mods and "--memory" in mods[0]
          and "--cpus" in mods[0] and "--nic1" in mods[0], str(mods)[:120])
    mgr.stop()

    # the user picked another size: a NEW chat's copy boots fresh with it (once); the others keep theirs
    cfg.vm.profile, cfg.vm.memory_mb = "custom", 8192
    third = mgr.spaces.create("Chat three")
    cli.calls.clear()
    mgr.ensure(third.id, None)
    copy3 = mgr._id()
    check("another size: the new copy boots fresh with it (8 GB) instead of the master copy's 16 GB",
          ("discardstate", copy3) in cli.calls and cli.info(copy3).get("memory") == "8192"
          and cli.info(base).get("memory") == "16384", str(cli.calls)[:200])
    cfg.vm.profile, cfg.vm.memory_mb = "auto", 0
    mgr.stop_on_quit()
    check("the app quits: VirtualBox saves it by itself (no waiting)", mgr.state == "off")

    # a VM space deleted: its copy goes too (the master copy and the other copies stay)
    mgr.forget_space(third.id)
    check("a VM space deleted: its own copy of the VM goes too", not cli.exists(copy3) and cli.exists(copy1)
          and cli.exists(base) and third.id not in vbox.load_info(root).clones)
    cli.delete(copy2)                                       # (deleted in VirtualBox by hand)
    news.clear()
    mgr.ensure(other.id, None)
    copy2b = mgr._id()
    check("a copy deleted in VirtualBox: the chat simply gets a new one", mgr.state == "ready"
          and copy2b not in (copy2, base) and cli.exists(copy2b), str(news))
    mgr.stop()

    # setup resumed after the app was closed during VirtualBox's install
    info = vbox.load_info(root)
    info.ready, info.stage = False, "installing"
    vbox.save_info(root, info)
    news.clear()
    mgr.resume_setup()
    info = vbox.load_info(root)
    check("setup cut short by closing the app: watched again and finished", info.ready and any(
        k == "setup_done" for k, _ in news) and cli.state(base) == "poweroff", str(news[-1:]))
    mgr.delete_vm()
    check("delete: every chat's copy and the master copy gone from VirtualBox, the password gone, the VM spaces stay",
          vbox.load_info(root) is None and not cli.vms and creds.get("vm:" + vbox.vm_name()) is None
          and mgr.spaces.get(other.id) is not None)


def setup_watchdog() -> None:
    """The installer freezes (the VM's screen stops changing, even its clock): the VM is reset, the install starts
    over by itself and finishes - the user is told."""
    from pixelcat.llm.external import MemoryCredentials
    from pixelcat.settings import load_config
    from pixelcat.vm import vbox
    from pixelcat.vm import vboxmanager as vm_mod

    cfg = load_config()
    cfg.vm.enabled = True
    cli = FakeCli(TEST / "work" / "vboxstuck")
    con = FakeConsole()
    con.level = 0
    news: list[tuple[str, str]] = []
    mgr = vm_mod.VBoxManager(cfg, lambda k, t: news.append((k, t)), cli=cli, creds=MemoryCredentials({}), hw=hw,
                             root=TEST / "work" / "vmstuck", console_factory=lambda vid: con)
    real = (vbox.ubuntu_release, vbox.fetch, vbox.create_vm, vbox.clean_after_setup, vm_mod.STUCK_S)

    def fake_create(c, plan, password, base, progress):  # type: ignore[no-untyped-def]
        v = cli.add(vbox.vm_name(), "running")
        return vbox.VmInfo(vbox.vm_name(), plan.os, v["UUID"], time.time(), False, "installing", "", plan.label)

    vbox.ubuntu_release = lambda: ("ubuntu-24.04.5-desktop-amd64.iso", "https://example/u.iso", "f" * 64)
    vbox.fetch = lambda url, dest, sha="", progress=None, cancel=None: (dest.parent.mkdir(parents=True, exist_ok=True),
                                                                        dest.write_bytes(b"iso"))[-1] and dest
    vbox.create_vm = fake_create
    vbox.clean_after_setup = lambda c, vm: None
    vm_mod.STUCK_S = 2.0
    try:
        th = threading.Thread(target=mgr.setup, args=("linux",), daemon=True)
        th.start()
        reset = wait_for(lambda: any(c[0] == "reset" for c in cli.calls), 20)
        con.level = 3                                       # (after the reset the install goes through)
        th.join(20)
        info = vbox.load_info(TEST / "work" / "vmstuck")
        check("setup watchdog: a frozen installer is reset, the install starts over by itself and finishes",
              reset and info is not None and info.ready and any("starting it over" in t for _k, t in news)
              and sum(1 for c in cli.calls if c[0] == "reset") == 1, str([t for _k, t in news][-3:]))
    finally:
        vbox.ubuntu_release, vbox.fetch, vbox.create_vm, vbox.clean_after_setup, vm_mod.STUCK_S = real


def manager_windows() -> None:
    """A Windows VM: the REAL agent (dry) through the link and the shared folders."""
    from pixelcat.llm.external import MemoryCredentials
    from pixelcat.settings import load_config
    from pixelcat.vm import vbox
    from pixelcat.vm import manager as manager_mod
    from pixelcat.vm.vboxmanager import VBoxManager

    cfg = load_config()
    cfg.vm.enabled = True
    root = TEST / "work" / "vmwin"
    cli = FakeCli(TEST / "work" / "vboxwin")
    v = cli.add(vbox.vm_name(), "saved")
    vbox.save_info(root, vbox.VmInfo(vbox.vm_name(), "windows", v["UUID"], time.time(), True, "", "", "Windows 11 Pro"))
    news: list[tuple[str, str]] = []
    mgr = VBoxManager(cfg, lambda k, t: news.append((k, t)), cli=cli, creds=MemoryCredentials({"vm:" + vbox.vm_name():
                                                                                           "pw"}),
                      hw=hw, root=root, console_factory=lambda vid: FakeConsole())
    procs: list[subprocess.Popen] = []

    def boot() -> None:                                   # ("Windows logs on and the agent starts")
        link = cli.shares["PixelCatLink"][0] if "PixelCatLink" in cli.shares else str(mgr.link.folder)
        env = dict(os.environ, APPDATA=str(TEST / "guest" / "roaming"), LOCALAPPDATA=str(TEST / "guest" / "local"),
                   PIXELCAT_INSTANCE="vboxguest", PIXELCAT_VM_SPACE=str(TEST / "guest" / "space"))
        procs.append(subprocess.Popen([PY, str(ROOT / "main.py"), "--vm-agent", link, "--vm-dry"], env=env,
                                      creationflags=0x08000000))

    cli.on_start = lambda: threading.Timer(0.5, boot).start()
    prog = manager_mod.program_dir
    manager_mod.program_dir = lambda: ROOT / "dist"
    import pixelcat.vm.vboxmanager as vm_mod

    vm_mod.program_dir = lambda: ROOT / "dist"
    try:
        space = mgr.spaces.create("Win chat")
        mgr.ensure(space.id, None)
        ok = (mgr.state == "ready" and cli.shares.get("PixelCatLink", ("",))[0] == str(mgr.link.folder)
              and cli.shares.get("PixelCatProgram", ("", False))[1] is True and cli.shares["PixelCatSpace"][2] is None
              and cli.props.get("/PixelCat/Token") == (mgr.link.folder / "vbox-token").read_text(encoding="utf-8"))
        check("Windows VM: program (read-only), link and VM space shared, the agent's token set - it's up", ok,
              f"{mgr.state} {sorted(cli.shares)}")
        res = mgr.tool("look_at_screen", {})
        check("Windows VM: tools go to the agent inside (through the link)", bool(res.get("images")), str(res)[:80])
        res = mgr.call("install", {"package": "Microsoft.Paint", "source": "winget"})
        check("Windows VM: vm_install goes to the agent (winget)", res.get("ok") is True, str(res)[:80])
        mgr.stop()
        check("Windows VM: closing it saves it (the agent sleeps with it)", cli.state(mgr._id()) == "saved")
    finally:
        manager_mod.program_dir = prog
        vm_mod.program_dir = prog
        for p in procs:
            p.kill()


def tools_and_prompt() -> None:
    from pixelcat.llm import prompt
    from pixelcat.llm.tools import AppHooks, ToolBox
    from pixelcat.settings import load_config

    told: list[tuple[str, str]] = []
    cfg = load_config()
    cfg.vm.enabled = True
    vm = SimpleNamespace(downloads={}, download_key=lambda p: p.lower(), state="ready")
    box = ToolBox(cfg, AppHooks(lambda a: "", lambda s, label: "", lambda: "", lambda t: "", os.getpid(), vm=vm,
                                tell_user=lambda m, k: told.append((m, k)) or "ok"))
    names = box.names()
    check("tools: tell_user and vm_install are offered", "tell_user" in names and "vm_install" in names)
    spec, a = box.prepare("tell_user", {"message": "No Paint here - using Drawing", "kind": "alternative"})
    box.run(spec, a)
    check("tell_user: the user hears it (chat + notification)", told == [("No Paint here - using Drawing",
                                                                          "alternative")])
    _s, a = box.prepare("vm_install", {"package": "drawing", "source": "apt", "what": "Drawing", "why": "x",
                                       "safe": "yes"})
    _s, b = box.prepare("vm_install", {"package": "sketchy", "source": "snap", "what": "?", "why": "x",
                                       "safe": "unsure"})
    _s, c = box.prepare("vm_install", {"package": "sketchy", "source": "snap", "what": "?", "why": "x",
                                       "safe": "no"})
    check("vm_install: sure or unsure -> no card (the VM is the cat's sandbox); 'not safe' -> the user decides (also "
          "in auto mode)", not a.get("_force_confirm") and not b.get("_force_confirm") and c.get("_force_confirm")
          and c.get("_confirm") == "hard")
    lin = prompt.extras([], [], "", "you have your own VM (Ubuntu).", "vbox_linux")
    win = prompt.extras([], [], "", "you have your own VM (Windows).", "vbox_windows")
    check("prompt: each VM described as it is", "UBUNTU LINUX" in lin and "/home/cat/Cat" in lin and "vm_install" in lin
          and "WINDOWS 11 in VirtualBox" in win and "UBUNTU" not in win and "Sandbox" not in lin + win)
    main = prompt.build_system_prompt(names)
    check("prompt: a missing app never stops a request (another app, or install it in the VM - tell_user)",
          "AN APP ISN'T THERE" in main and "tell_user" in main)


# ------------------------------------------------------------------ the real VirtualBox (--live)
def live() -> None:
    from pixelcat.vm import vbox
    from pixelcat.vm.vboxhands import Hands

    cli = vbox.VBoxCli()
    if cli.exe is None:
        check("live: VirtualBox installed", False, "not installed - skipped")
        return
    iso = TEST / "TinyCore-current.iso"
    if not iso.exists():
        subprocess.run(["curl.exe", "-sSL", "-o", str(iso), "http://tinycorelinux.net/17.x/x86/release/"
                                                           "TinyCore-17.1.iso"], timeout=300)
    md5 = hashlib.md5(iso.read_bytes()).hexdigest() if iso.exists() else ""
    check("live: TinyCore's ISO, checksum as published", md5 == "42db5663757add090857059c096a6801", md5)
    if md5 != "42db5663757add090857059c096a6801":
        return
    name = "PixelCatTest-live"
    base = (TEST / "vms").resolve()
    copy = ""
    cli.run("unregistervm", name + "-copy", "--delete", check=False)
    cli.run("unregistervm", name, "--delete", check=False)
    try:
        cli.run("createvm", "--name", name, "--ostype", "Linux26", "--basefolder", str(base), "--register")
        cli.modify(name, "--memory", "512", "--cpus", "1", "--graphicscontroller", "vmsvga", "--vram", "32", "--mouse",
                   "usbtablet", "--usbohci", "on", "--nic1", "none", "--audio-enabled", "off", "--boot1", "dvd")
        cli.run("storagectl", name, "--name", "IDE", "--add", "ide")
        cli.run("storageattach", name, "--storagectl", "IDE", "--port", "0", "--device", "0", "--type", "dvddrive",
                "--medium", str(iso))
        disk = base / name / "disk.vdi"                     # (a small disk: the linked copy shares it)
        cli.run("createmedium", "disk", "--filename", str(disk), "--size", "64", "--format", "VDI")
        cli.run("storagectl", name, "--name", "SATA", "--add", "sata")
        cli.run("storageattach", name, "--storagectl", "SATA", "--port", "0", "--device", "0", "--type", "hdd",
                "--medium", str(disk))
        info = cli.info(name)
        check("live: showvminfo read (paths unescaped)", info.get("VMState") == "poweroff"
              and Path(info.get("CfgFile", "")).parent.exists(), info.get("CfgFile", ""))
        cli.start(name)
        check("live: started headless (no window)", cli.state(name) == "running")
        con = vbox.Console(name)
        shot, w, h = con.screenshot()
        check("live: a picture of its screen", shot[:4] == b"\x89PNG" and w > 0 and h > 0, f"{w}x{h}")
        hands = Hands(con, lambda e, a, w_: {"error": "no guest additions"}, lambda t, d: None)
        r = hands.tool("look_at_screen", {})
        check("live: look_at_screen through the hands", bool(r.get("images")), r.get("text", "")[:60])
        def menu_up() -> bool:                              # (TinyCore's boot menu: its blue box)
            img = QImage.fromData(con.screenshot()[0], "PNG")
            if img.width() != 720:
                return False
            cs = [img.pixelColor(x, 205) for x in (120, 600)]       # (inside the box, below its text)
            return all(c.blue() > 120 and c.red() < 60 for c in cs)

        menu = wait_for(menu_up, 90, 0.5)
        time.sleep(1.0)
        before = hands._thumb()
        hands.tool("press_keys", {"keys": "tab", "_see": False})       # (the boot menu's edit line)
        time.sleep(0.5)
        hands.tool("type_text", {"text": " pixelcat Test 123", "_see": False})
        time.sleep(0.8)
        after = hands._thumb()
        img = QImage.fromData(con.screenshot()[0], "PNG")
        img.save(str(TEST / "live-typed.png"))
        check("live: its keyboard - the text shows on its screen (picture: build\\vboxtest\\live-typed.png)",
              menu and con.size() == (720, 400) and hands._changed(before, after) > 0.001,
              f"{hands._changed(before, after):.4f}")
        hands.tool("press_keys", {"keys": "esc", "_see": False})
        share = TEST / "work" / "share"
        share.mkdir(parents=True, exist_ok=True)
        cli.share(name, vbox.SHARE_SPACE, share, False, None)
        listed = vbox.SHARE_SPACE in cli.run("showvminfo", name)
        cli.unshare(name, vbox.SHARE_SPACE)
        check("live: a shared folder added and removed while it runs", listed)
        t = time.monotonic()
        cli.save(name)
        saved = cli.state(name) == "saved"
        cli.start(name)
        check("live: saved and woken again", saved and cli.state(name) == "running", f"{time.monotonic() - t:.1f} s")
        con.close()
        con = vbox.Console(name)
        check("live: pictures after waking (a fresh session)", con.screenshot()[0][:4] == b"\x89PNG")
        gui = cli.gui_exe()
        if gui is not None and gui.exists():
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 7
            p = subprocess.Popen([str(gui), "--startvm", name, "--separate"], startupinfo=si)
            time.sleep(6)
            fg_pid = 0
            import ctypes
            from ctypes import wintypes

            pid = wintypes.DWORD()
            ctypes.windll.user32.GetWindowThreadProcessId(ctypes.windll.user32.GetForegroundWindow(), ctypes.byref(pid))
            fg_pid = pid.value
            alive = p.poll() is None
            p.kill()
            p.wait(10)
            time.sleep(2)
            check("live: its own window opens minimized (never takes the front), closing it leaves the VM running",
                  alive and fg_pid != p.pid and cli.state(name) == "running")
        cli.snapshot(name, vbox.BASE_SNAPSHOT)
        snap_ok = vbox.BASE_SNAPSHOT in cli.snapshots(name)
        cli.poweroff(name)
        t = time.monotonic()
        copy = cli.clone(name, vbox.BASE_SNAPSHOT, name + "-copy", base / "chats")
        made = time.monotonic() - t
        st = cli.state(copy)
        cli.start(copy)
        c2 = vbox.Console(copy)
        pic = c2.screenshot()[0]
        c2.close()
        check("live: the master copy (a snapshot of it running) and a chat's linked copy - made in seconds, it "
              "starts where the master copy was", snap_ok and st == "saved" and made < 60 and pic[:4] == b"\x89PNG"
              and cli.state(copy) == "running", f"made in {made:.1f} s")
        con.close()
    finally:
        if copy:                                          # (a copy first: it hangs on the master copy's disk)
            cli.run("controlvm", copy, "poweroff", check=False)
            time.sleep(2)
            cli.run("unregistervm", copy, "--delete", check=False)
        cli.run("controlvm", name, "poweroff", check=False)
        time.sleep(2)
        cli.run("unregistervm", name, "--delete", check=False)
        cli.run("closemedium", "dvd", str(iso), check=False)
    check("live: the test VMs are gone again", not cli.exists(name) and not cli.exists(name + "-copy"))


def main() -> int:
    from pixelcat.logsetup import setup_logging

    setup_logging(debug=False)
    app = QApplication.instance() or QApplication([])
    parsers()
    templates()
    availability_and_install()
    tools_and_prompt()
    manager_linux(app)
    setup_watchdog()
    manager_windows()
    if LIVE:
        live()
    passed = sum(1 for _n, ok, _i in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
