"""The cat's VM in the app (developer tool) - no VirtualBox, no windows, no model.

A stand-in for VirtualBox with a Windows VM: starting the VM starts the REAL agent (main.py --vm-agent <link>
--vm-dry) as a process on this PC; the folders VirtualBox would share with the VM (the chat's VM space as
C:\\Cat, the workspace as C:\\Workspace) are junctions the stand-in points elsewhere when the shares change - like
a VM's shared folders.  So the link, the agent, the VM manager and the app are the real ones; only the VM's
screen and hands are fakes in dry mode (it never touches this PC's mouse, keyboard or screen).

Checks: the profiles and the PC check (recommend, fit, custom), never sharing Pixel Cat's own data with the
VM, Setup's VM part, routing in background mode (no cards, the user told it works in the VM, a VM space per
chat named after it, file tools by path), the live picture and the summary, the user stepping into the VM (the
cat waits and says so), downloads (risky ones always asked, also in auto mode) and running them, delivering
checked work into the workspace (backups), a crashed agent repaired (the user told), a VM that stays broken
(the options), closing it, a PC without VirtualBox (background mode on the PC, said once), an agent that
refuses to run, the chat history and the menu.
Data in build\\vmtest (APPDATA/LOCALAPPDATA redirected).
Usage:  python tools/vm_test.py
"""
from __future__ import annotations

import html as html_mod
import json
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
TEST = ROOT / "build" / "vmtest"
GUEST = TEST / "guest"                              # what the agent sees as C:\Cat and C:\Workspace (junctions)


def _unjunction(p: Path) -> None:
    if os.path.isjunction(p):
        os.rmdir(p)                                 # (the junction only - never what it points to)


for _j in ("Cat", "Workspace"):
    _unjunction(GUEST / _j)
shutil.rmtree(TEST, ignore_errors=True)
TEST.mkdir(parents=True)
os.environ["APPDATA"] = str(TEST / "roaming")
os.environ["LOCALAPPDATA"] = str(TEST / "local")
os.environ["PIXELCAT_INSTANCE"] = "vmtest"
os.environ["PIXELCAT_NO_ADMIN"] = "1"               # (never Windows' admin prompt on this PC)
os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "0")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pixelcat import persistence  # noqa: E402
from pixelcat.logsetup import setup_logging  # noqa: E402

persistence.REG_PATH = r"Software\PixelCatVmTest\ProtectedSaves"
PY = sys.executable
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, info: str = "") -> None:
    results.append((name, ok, info))
    print(("PASS " if ok else "FAIL ") + name + (f"  ({info})" if info else ""), flush=True)


def _png() -> bytes:
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QColor, QImage

    img = QImage(960, 540, QImage.Format.Format_RGB32)
    img.fill(QColor(40, 90, 160))
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    return bytes(buf.data())


class FakeVBox:
    """VirtualBox's stand-in (VBoxManage) with the cat's Windows VM: starting it starts the real agent in dry
    mode; the VM space and the workspace it gets are junctions that follow the shared folders."""

    def __init__(self, name: str) -> None:
        self.folder = TEST / "vbox"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.exe: Path | None = self.folder / "VBoxManage.exe"
        self.vm = {"name": name, "UUID": "11111111-2222-3333-4444-555555555555", "VMState": "poweroff",
                   "memory": "8192", "cpus": "4"}
        self.shares: dict[str, tuple[str, bool]] = {}
        self.props: dict[str, str] = {}
        self.proc: subprocess.Popen | None = None
        self.starts = 0
        self.resets = 0
        self.fail_starts = 0
        self.agent_runs = 0                         # the agent started again inside (its scheduled task)
        self.restarts_agent = True                  # a reset / the scheduled task brings the agent back
        self.real_agent = False                     # without --vm-dry: it must refuse (not the cat's VM)
        self.calls: list[tuple[str, ...]] = []

    def run(self, *args: str, timeout: float = 120.0, check: bool = True) -> str:
        self.calls.append(tuple(args))
        return "Processor supports HW virtualization: yes\n" if args[:2] == ("list", "hostinfo") else ""

    def version(self) -> str:
        return "7.2.22r175245"

    def exists(self, vm: str) -> bool:
        return vm in (self.vm["name"], self.vm["UUID"])

    def info(self, vm: str) -> dict[str, str]:
        return dict(self.vm) if self.exists(vm) else {}

    def state(self, vm: str) -> str:
        return self.vm["VMState"] if self.exists(vm) else ""

    def start(self, vm: str) -> None:
        from pixelcat.vm.vbox import VBoxError

        self.starts += 1
        if self.fail_starts:
            self.fail_starts -= 1
            raise VBoxError("(test) the VM doesn't start")
        self.vm["VMState"] = "running"
        threading.Thread(target=self._spawn, daemon=True).start()

    def _spawn(self) -> None:
        end = time.time() + 10                      # ("Windows signs in, the agent starts" - once the folders are there)
        while "PixelCatLink" not in self.shares and time.time() < end:
            time.sleep(0.05)
        time.sleep(0.3)
        if self.vm["VMState"] != "running" or (self.proc is not None and self.proc.poll() is None):
            return
        env = dict(os.environ, APPDATA=str(TEST / "agent" / "roaming"), LOCALAPPDATA=str(TEST / "agent" / "local"),
                   PIXELCAT_INSTANCE="vmguest", PIXELCAT_VM_SPACE=str(GUEST / "Cat"),
                   PIXELCAT_VM_WORKSPACE=str(GUEST / "Workspace"), NO_PROXY="127.0.0.1,localhost")
        self.proc = subprocess.Popen([PY, str(ROOT / "main.py"), "--vm-agent", self.shares["PixelCatLink"][0]]
                                     + ([] if self.real_agent else ["--vm-dry"]), env=env, creationflags=0x08000000)

    def kill_agent(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(10)

    def _off(self, state: str) -> None:
        self.vm["VMState"] = state
        self.kill_agent()

    def save(self, vm: str) -> None:
        self._off("saved")

    def acpi(self, vm: str) -> None:
        self._off("poweroff")

    def poweroff(self, vm: str) -> None:
        self._off("poweroff")

    def reset(self, vm: str) -> None:
        self.resets += 1
        self.kill_agent()
        if self.restarts_agent:
            threading.Thread(target=self._spawn, daemon=True).start()

    def resume(self, vm: str) -> None:
        self.vm["VMState"] = "running"

    def modify(self, vm: str, *args: str) -> None:
        self.calls.append(("modifyvm",) + args)

    def share(self, vm: str, name: str, host: Path, readonly: bool, mount: str | None = None) -> None:
        import _winapi

        self.shares[name] = (str(host), readonly)
        guest = {"PixelCatSpace": GUEST / "Cat", "PixelCatWorkspace": GUEST / "Workspace"}.get(name)
        if guest is not None:
            GUEST.mkdir(parents=True, exist_ok=True)
            _unjunction(guest)
            _winapi.CreateJunction(str(Path(host).resolve()), str(guest))

    def unshare(self, vm: str, name: str) -> None:
        self.shares.pop(name, None)
        guest = {"PixelCatSpace": GUEST / "Cat", "PixelCatWorkspace": GUEST / "Workspace"}.get(name)
        if guest is not None:
            _unjunction(guest)

    def set_prop(self, vm: str, key: str, value: str) -> None:
        self.props[key] = value

    def gui_exe(self) -> Path | None:
        return None


class FakeConsole:
    """VirtualBox's console: a still picture of the VM's screen; programs inside = the agent's scheduled task."""

    def __init__(self, fake: FakeVBox) -> None:
        self.fake = fake
        self.png = _png()

    def screenshot(self) -> tuple[bytes, int, int]:
        return self.png, 960, 540

    def size(self) -> tuple[int, int]:
        return 960, 540

    def desktop_up(self, user: str = "") -> bool:
        return True

    def video_hint(self, w: int, h: int) -> None:
        pass

    def close(self) -> None:
        pass

    def run(self, user: str, password: str, exe: str, args: list[str], env=None, wait_s: float = 0.0,  # type: ignore[no-untyped-def]
            cwd: str = "", cancel=None) -> dict:
        if exe.lower().endswith("schtasks.exe"):
            self.fake.agent_runs += 1
            if self.fake.restarts_agent:
                self.fake.kill_agent()
                threading.Thread(target=self.fake._spawn, daemon=True).start()
        return {"started": True, "exit": 0, "output": ""}


class Files(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = b"MZ (test program)" if self.path.endswith(".exe") else b"hello from the test server\n"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_a) -> None:  # type: ignore[no-untyped-def]
        pass


def unit_checks() -> None:
    from pixelcat import installer, paths
    from pixelcat.llm.tools import critical_flags, download_flags
    from pixelcat.vm import profiles, vbox
    from pixelcat.vm.vbox import VBoxAvailability, VBoxError

    def hw(ram: float, cores: int, disk: float = 400.0):  # type: ignore[no-untyped-def]
        return SimpleNamespace(ram_gb=ram, cores=cores, disk_free_gb=disk, gpus=[])

    big, mid, small = hw(64, 20), hw(16, 8), hw(8, 4)
    check("profiles: a strong PC gets Very high, 16 GB/8 cores High, 8 GB none (background mode on the PC)",
          profiles.advise(big).profile == "very_high" and profiles.advise(mid).profile == "high"
          and profiles.advise(small).profile is None and "background mode" in profiles.advise(small).why,
          f"{profiles.advise(big).profile} {profiles.advise(mid).profile} {profiles.advise(small).profile}")
    check("...a local AI model keeps its memory (64 GB with a 30 GB model: High), a full disk means no VM",
          profiles.advise(big, 30).profile == "high" and profiles.advise(hw(64, 20, 30)).profile is None,
          f"{profiles.advise(big, 30).profile}")
    f_too, f_tight, f_ok = (profiles.fit(g * 1024, mid) for g in (24, 10, 6))
    f_min = profiles.fit(2048, mid)
    check("custom sizes: too much / tight / fine; less than 4 GB is raised to the minimum",
          (f_too.verdict, f_tight.verdict, f_ok.verdict) == ("too_much", "tight", "fine")
          and f_min.memory_mb == 4096 and "minimum" in f_min.message, f_tight.message)
    mb, fps, label = profiles.resolve(SimpleNamespace(profile="custom", memory_mb=10 * 1024, fps=0), mid)
    check("resolve: custom 10 GB; auto = the recommended profile", mb == 10240 and label == "Custom · 10 GB"
          and profiles.resolve(SimpleNamespace(profile="auto", memory_mb=0, fps=0), big)[0] == 16384, label)
    refused = []
    for bad in (paths.data_dir(), Path(os.environ["LOCALAPPDATA"]) / "PixelCat" / "browser",
                Path(os.environ["LOCALAPPDATA"])):
        bad.mkdir(parents=True, exist_ok=True)
        try:
            vbox.check_share(bad)
        except VBoxError:
            refused.append(bad.name)
    fine = vbox.vm_root() / "spaces" / "x"
    fine.mkdir(parents=True, exist_ok=True)
    vbox.check_share(fine)
    check("never shares Pixel Cat's own data (keys, the cat's browser logins) with the VM - its VM spaces yes",
          len(refused) == 3, str(refused))
    t0 = time.time()
    real = vbox.check()
    check("this PC: the check says plainly whether VirtualBox can run here (and why not)",
          real.ready == (real.problem() == "") and (real.ready or len(real.problem()) > 20),
          f"{time.time() - t0:.1f} s: {real.problem()[:120] or 'ready'}")
    check("downloads: http, bare IP, unknown program sites, shorteners, double extensions and doubts are flagged",
          len(download_flags("http://1.2.3.4/x.exe", "x.exe", "yes")) == 3
          and download_flags("https://bit.ly/abc", "a", "yes") and download_flags("https://a.com/b.pdf.exe",
                                                                                   "b.pdf.exe", "yes")
          and download_flags("https://www.python.org/ftp/python.exe", "python.exe", "yes") == []
          and download_flags("https://www.python.org/ftp/python.exe", "python.exe", "unsure") != [])
    red = {"program over http from a bare IP": critical_flags("http://1.2.3.4/x.exe", "x.exe", "yes"),
           "shortener": critical_flags("https://bit.ly/abc", "a", "yes"),
           "double extension": critical_flags("https://a.com/b.pdf.exe", "b.pdf.exe", "yes"),
           "the AI says not safe": critical_flags("https://a.com/x.zip", "x.zip", "no"),
           "a program after all": critical_flags("http://1.2.3.4/tool", "tool", "yes", program=True)}
    calm = {"unsure": critical_flags("https://unknown.example/tool.exe", "tool.exe", "unsure"),
            "a document over http": critical_flags("http://1.2.3.4/notes.txt", "notes.txt", "unsure")}
    check("the VM is the cat's sandbox - only red flags are the user's call (the AI says NOT safe, a disguised name, a "
          "hidden source, a program from a bare IP or plain http); unsure, unknown sites and documents just happen",
          all(red.values()) and not any(calm.values()), f"{red} {calm}")
    # Setup's VM part
    lay = installer.layout()
    missing = VBoxAvailability(installed=False, virtualization=True, can_elevate="password")
    vp = installer.vm_plan(lay, big, 0.0, missing)
    keys = [k for k, _l in vp.options()]
    check("Setup: no VirtualBox and no admin rights here - no VM by default, but every size can be chosen "
          "(with what it takes); no Windows Sandbox anywhere", vp.choice == "none" and keys[0] == "very_high"
          and "custom" in keys and "IT" in vp.describe("very_high") and "(recommended)" in vp.options()[0][1]
          and "Sandbox" not in " ".join(lbl + vp.describe(k) for k, lbl in vp.options()), str(keys))
    novt = installer.vm_plan(lay, big, 0.0, VBoxAvailability(installed=True, version="7.2.22", virtualization=False))
    check("...virtualization off: only 'No VM', and why", [k for k, _l in novt.options()] == ["none"]
          and "BIOS" in novt.describe("none"), novt.describe("none")[:80])
    on = VBoxAvailability(installed=True, version="7.2.22", virtualization=True, can_elevate="yes")
    (lay.data_dir / "config.json").parent.mkdir(parents=True, exist_ok=True)
    (lay.data_dir / "config.json").write_text(json.dumps({"vm": {"enabled": False, "engine": "sandbox",
                                                                 "graphics": True}}), encoding="utf-8")
    vr = installer.vm_plan(lay, mid, 0.0, on)
    note = installer.setup_vm(lay, vr, lambda _t: None)
    written = json.loads((lay.data_dir / "config.json").read_text(encoding="utf-8")).get("vm", {})
    check("...VirtualBox there: the recommended size is chosen by itself and written to config.json - the cat sets "
          "its VM up when it starts (older versions' engine/graphics keys dropped)",
          vr.choice == "high" and written.get("enabled") is True and written.get("profile") == "auto"
          and written.get("vbox_setup") is True and "engine" not in written and "graphics" not in written
          and "sets up its VM" in note and "install VirtualBox" not in note, f"{vr.choice} {written} {note}")
    vr2 = installer.vm_plan(lay, mid, 0.0, missing)
    vr2.choice, vr2.custom_gb = "custom", 5
    note2 = installer.setup_vm(lay, vr2, lambda _t: None)
    written = json.loads((lay.data_dir / "config.json").read_text(encoding="utf-8")).get("vm", {})
    check("...an update keeps the VM ('keep'); custom 5 GB without VirtualBox: written, the cat asks to install it",
          installer.vm_plan(lay, mid, 0.0, on).choice == "keep" and written.get("memory_mb") == 5120
          and written.get("profile") == "custom" and "asks to install VirtualBox" in note2, note2)
    (lay.data_dir / "config.json").unlink(missing_ok=True)


def main() -> int:  # noqa: C901 - one long story, like the other tests
    setup_logging(False)
    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    unit_checks()
    from pixelcat import settings
    from pixelcat.app import PixelCatApp
    from pixelcat.llm.prompt import build_system_prompt
    from pixelcat.persistence import SavedState
    from pixelcat.settings import load_config
    from pixelcat.vm import manager, vbox
    from pixelcat.vm import vboxmanager as vbm

    vbm.STALE_S = 8.0                                      # (production: 20 s - shorter here, not too short on a busy PC)
    vbm.BOOT_TIMEOUT = 60.0
    vbm.AGENT_WAIT_S = 15.0
    prog = TEST / "prog"
    prog.mkdir(exist_ok=True)
    manager.program_dir = vbm.program_dir = lambda: prog   # (the agent comes from main.py here)
    settings.save_user_setting = lambda k, v: None
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Files)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    cfg = load_config()
    cfg.vm.enabled = True
    saved = SavedState(autostart_asked=True)
    saved.background_mode = True
    pet = PixelCatApp(app, cfg, saved, selftest=1)
    fake = FakeVBox(vbox.vm_name())
    pet.vm.cli = fake
    pet.vm._console_factory = lambda vid: FakeConsole(fake)
    pet.vm._avail = None
    vbox.save_info(pet.vm.root, vbox.VmInfo(vbox.vm_name(), "windows", fake.vm["UUID"], time.time(), True, "", "",
                                            "Windows 11 Pro"))
    pet.creds.set("vm:" + vbox.vm_name(), "test-password")
    pet.open_chat = lambda: None                                      # type: ignore[method-assign]  (never shown)
    pet._show_chat_quietly = lambda: None                             # type: ignore[method-assign]
    told: list[tuple[str, str]] = []
    pet._tray_message = lambda title, text, *_a: told.append((title, text))   # type: ignore[method-assign]
    sent: list[list] = []
    pet._request = lambda: sent.append(list(pet.history))             # type: ignore[method-assign]  (no model)
    chat = pet._ensure_chat()

    def pump(cond, timeout: float = 60.0) -> bool:  # type: ignore[no-untyped-def]
        end = time.time() + timeout
        while time.time() < end:
            app.processEvents()
            if cond():
                return True
            time.sleep(0.02)
        app.processEvents()
        return bool(cond())

    def ai_calls(name: str, args: dict, timeout: float = 90.0, where: str | None = "vm") -> None:
        """The model asks for a tool (as if it had answered with this call) - in a new request it first
        decides where to work (``where``: work_mode vm / background)."""
        if not pet._task_active:
            pet.history.append({"role": "user", "content": "Plan my trip to Lisbon"})
            pet._begin_task()
            if where:
                pet._pending_calls = [{"name": "work_mode", "arguments": {"mode": where, "reason": "test"}}]
                pet._had_results = False
                pet._next_call()
        pet._pending_calls = [{"name": name, "arguments": args}]
        pet._had_results = False
        n = len(sent)
        pet._next_call()
        pump(lambda: len(sent) > n or chat._confirm_cb is not None or chat._choice_cb is not None, timeout)

    def answer(ans: str) -> None:
        n = len(sent)
        chat._answer(ans)
        pump(lambda: len(sent) > n, 60)

    def last_tool() -> str:
        return str(next((m for m in reversed(pet.history) if m.get("role") == "tool" or m.get("_tool")),
                        {}).get("content"))

    def lines(since: int = 0) -> list[str]:
        return [m.text for m in chat.msgs[since:]]

    def end() -> None:
        pet._end_task()
        app.processEvents()

    try:
        sys_prompt = build_system_prompt(pet.toolbox.names(), "Pixel", True, pet._prompt_extras())
        check("VM on and VirtualBox there: the prompt explains the VM (Windows 11 in VirtualBox); its tools are offered",
              "YOUR VM:" in sys_prompt and "vm_deliver" in sys_prompt and "WINDOWS 11 in VirtualBox" in sys_prompt
              and "Sandbox" not in sys_prompt and {"vm", "vm_download", "vm_run", "vm_deliver"} <= set(pet.toolbox.names()))
        check("which calls go to the VM: desktop tools; files by path (VM paths and plain relative ones - not the PC's)",
              pet._vm_goes("click", {}) and pet._vm_goes("write_file", {"path": "files/a.txt"})
              and pet._vm_goes("read_file", {"path": "C:\\Cat\\files\\a.txt"})
              and pet._vm_goes("list_files", {"folder": "C:/Workspace"})
              and not pet._vm_goes("read_file", {"path": "documents/a.txt"})
              and not pet._vm_goes("read_file", {"path": "C:\\Users\\me\\a.txt"})
              and not pet._vm_goes("move_file", {"path": "files/a.txt", "to": "desktop/a.txt"})
              and not pet._vm_goes("set_volume", {}) and not pet._vm_goes("take_screenshot", {}))

        # ---------------------------------------------------------------- first: VM or PC? then it starts
        n0 = len(chat.msgs)
        ai_calls("look_at_screen", {}, where=None)
        check("background mode with a VM: nothing happens until the AI has decided where (VM or the user's PC) - "
              "and it's told to ask the user when unsure", "first decide WHERE" in last_tool()
              and "ask the user" in last_tool() and fake.starts == 0 and pet._vm_where is None, last_tool()[:120])
        ai_calls("work_mode", {"mode": "background", "reason": "your Teams"})
        check("work_mode background: the user's real PC (no VM for this request)", pet._vm_where == "pc"
              and not pet._vm_active() and pet.agent.background and fake.starts == 0)
        end()
        t0 = time.time()
        ai_calls("look_at_screen", {})
        res = last_tool()
        tool_msg = next(m for m in reversed(pet.history) if m.get("role") == "tool")
        new = lines(n0)
        check("background mode: look_at_screen runs in the VM - no card, it starts by itself, a picture comes back",
              chat._confirm_cb is None and "[test VM] look_at_screen" in res and "[in your VM]" in res
              and len(tool_msg.get("images") or []) == 1 and fake.starts == 1, f"{time.time() - t0:.1f} s: {res[:80]}")
        check("the user is told: it works in the VM (chat + notification), the VM starts and is ready",
              any("Working in my VM" in t for t in new) and any("Starting my VM" in t for t in new)
              and any("My VM is ready" in t for t in new) and any("Working in my VM" in t for _h, t in told),
              str(new)[:300])
        sp = pet.vm.spaces.get(pet.vm_space)
        check("this chat got its own VM space, named after it, with apps/browser/downloads/files/result",
              sp is not None and sp.name == "Plan my trip to Lisbon"
              and all((pet.vm.spaces.folder(sp.id) / d).is_dir() for d in manager.SPACE_DIRS))
        check("VirtualBox shares the program (read-only), the link and this chat's VM space - no workspace in chat "
              "mode; the agent's token is set", fake.shares.get("PixelCatProgram", ("", False))[1]
              and fake.shares.get("PixelCatSpace", ("", True)) == (str(pet.vm.spaces.folder(sp.id)), False)
              and "PixelCatWorkspace" not in fake.shares
              and fake.props.get("/PixelCat/Token") == (pet.vm.link.folder / "vbox-token").read_text(encoding="utf-8"),
              str(fake.shares))
        n1 = len(chat.msgs)
        ai_calls("write_file", {"path": "files/plan.md", "content": "# Lisbon\n- Day 1: Alfama\n"})
        written = pet.vm.spaces.folder(sp.id) / "files" / "plan.md"
        check("write_file with a VM path: written in the VM (its space), no card, shown with 🖥",
              written.is_file() and "Alfama" in written.read_text(encoding="utf-8") and chat._confirm_cb is None
              and any(t.startswith("🖥") for t in lines(n1)), last_tool()[:100])
        ai_calls("read_file", {"path": "files/plan.md"})
        check("read_file reads it back from the VM", "Day 1: Alfama" in last_tool())
        link0 = Path(fake.shares["PixelCatLink"][0])
        inbox = json.loads((link0 / "inbox.json").read_text(encoding="utf-8"))
        check("the mailbox: requests go into ONE inbox file the agent reads by name (a shared folder's listing can "
              "be seen late inside a VM) - answered ones leave it, no request files pile up",
              inbox == {"reqs": []} and not any((link0 / "to_guest").iterdir()), str(inbox)[:120])

        # ---------------------------------------------------------------- the live picture and the summary
        pet._vm_bar()
        check("the chat's VM bar: what runs, Hide picture / Open window / Summary / Stop VM",
              not chat.vm_bar.isHidden() or chat.vm_bar.text() != "", chat.vm_bar.text()[:200])
        bar = chat.vm_bar.text()
        check("...links for all of it", all(f'href="{k}"' in bar for k in ("nolive", "window", "summary", "stop"))
              and "My VM (" in bar, bar[:200])
        pet.vm.live(True)
        got = pump(lambda: pet.vm.frame() is not None, 15)
        f = pet.vm.frame()
        if f is not None:
            chat.set_vm_frame(f[0])
        check("live picture: while someone watches, VirtualBox's picture of the VM comes as JPEG frames; the chat "
              "shows them (watch only)", got and f is not None and f[0][:2] == b"\xff\xd8" and chat._vm_pix is not None
              and chat._vm_pix.width() > 100)
        pet.vm.live(False)
        pet._vm_action("nolive")
        check("...Hide picture: the bar offers Watch live again", 'href="live"' in chat.vm_bar.text())
        pet._vm_action("live")
        acts = pet.vm.activity(40)
        check("the activity log: what the cat did in the VM, step by step",
              any("look_at_screen" in str(a.get("did")) for a in acts) and any("plan.md" in str(a.get("did"))
                                                                               for a in acts), str(acts[-3:])[:200])
        n2 = len(chat.msgs)
        pet._vm_action("summary")                          # (a task is running: a quick recap)
        check("Summary while the cat works: the latest steps right away", any("Lately in my VM" in t for t in lines(n2)))
        end()
        k = len(sent)
        pet._vm_action("summary")
        check("Summary otherwise: the AI is asked to sum it up", len(sent) > k and "Sum up briefly" in
              str(pet.history[-1].get("content")))
        end()

        # ---------------------------------------------------------------- the user steps in
        (link0 / "dry_user").write_text("x")
        threading.Timer(3.0, lambda: (link0 / "dry_user").unlink(missing_ok=True)).start()
        n3 = len(chat.msgs)
        t0 = time.time()
        ai_calls("click", {"x": 10, "y": 10})
        took = time.time() - t0
        new = lines(n3)
        check("the user uses the VM: the cat waits for them (and says so - chat + notification), then goes on",
              took > 2.5 and any("You're using my VM" in t for t in new) and any("going on in the VM" in t for t in new)
              and any("You're using my VM" in t for _h, t in told) and "[test VM] click" in last_tool(),
              f"{took:.1f} s {new[-3:]}")
        end()
        pump(lambda: any(m.role == "files" and "vm-screen-" in m.text for m in chat.msgs), 15)
        shots = list((pet.vm.spaces.folder(sp.id) / "screens").glob("vm-screen-*.png"))
        check("a request that changed the VM's desktop and handed nothing over: the VM's screen comes into the chat "
              "as a picture card (seen without watching the VM - open, copy, save); the prompt says to save and hand "
              "over finished work without asking", len([m for m in chat.msgs if m.role == "files"
                                                        and "vm-screen-" in m.text]) == 1
              and len(shots) == 1 and shots[0].read_bytes()[:4] == b"\x89PNG"
              and "want me to save it?" in sys_prompt, str(shots))

        # ---------------------------------------------------------------- downloads and programs
        pet.saved.auto_mode = True
        ai_calls("vm_download", {"url": f"http://127.0.0.1:{port}/setup.exe", "what": "a test tool",
                                 "publisher": "nobody", "why": "testing", "safe": "yes"})
        shown = html_mod.unescape(chat.confirm_label.text()) if chat._confirm_cb is not None else ""
        check("a risky download is the user's call - even in auto mode - with every detail (what, who, where, why, "
              "the warnings)", "a test tool" in shown and "nobody" in shown and "setup.exe" in shown and "Why: testing"
              in shown and "isn't https" in shown and "bare IP" in shown and not chat.always_btn.isVisibleTo(chat),
              shown[:300])
        answer("yes")
        dl = pet.vm.spaces.folder(sp.id) / "downloads" / "setup.exe"
        key = next((k for k in pet.vm.downloads if k.endswith("setup.exe")), "")
        check("...yes: downloaded into the VM space, with its size and SHA-256; it's a program - the AI is told",
              dl.is_file() and bool(key) and "SHA-256" in last_tool() and "program" in last_tool(), last_tool()[:160])
        ai_calls("vm_run", {"path": key, "wait": 5})
        check("...running it after the user's yes: no second card", chat._confirm_cb is None and "Ran" in last_tool(),
              last_tool()[:120])
        ai_calls("vm_download", {"url": f"http://127.0.0.1:{port}/notes.txt", "what": "notes", "why": "x",
                                 "safe": "unsure"})
        notes = pet.vm.spaces.folder(sp.id) / "downloads" / "notes.txt"
        check("an unsure download of a document just happens in the VM (no card - its sandbox); the AI hears what's "
              "worth knowing", chat._confirm_cb is None and notes.is_file() and "Worth knowing" in last_tool()
              and "not sure" in last_tool(), last_tool()[:160])
        pet.vm.downloads[key]["approved"] = False
        pet.vm.downloads[key]["critical"] = []
        pet.vm.downloads[key]["signature"] = "NotSigned"
        ai_calls("vm_run", {"path": key, "wait": 5})
        check("running an unsigned program without red flags: no card in the VM", chat._confirm_cb is None
              and "Ran" in last_tool(), last_tool()[:120])
        pet.vm.downloads[key]["critical"] = ["it isn't https - it could be changed on the way"]
        ai_calls("vm_run", {"path": key})
        check("...a program with red flags the user didn't approve yet asks (also in auto mode)",
              chat._confirm_cb is not None)
        answer("no")
        pet.saved.auto_mode = False
        end()

        # ---------------------------------------------------------------- work mode: deliver checked work
        ws = TEST / "workspace"
        ws.mkdir(exist_ok=True)
        (ws / "report.md").write_text("old report", encoding="utf-8")
        pet.set_workspace(str(ws))
        n4 = len(chat.msgs)
        ai_calls("write_file", {"path": "result/report.md", "content": "# Report\nAll checked.\n", "overwrite": True})
        check("work mode: the workspace is shared with the VM READ-ONLY - swapped in, no restart (the user is told)",
              Path(fake.shares.get("PixelCatWorkspace", ("", False))[0]).resolve() == ws.resolve()
              and fake.shares["PixelCatWorkspace"][1] is True and fake.starts == 1
              and any("no restart needed" in t for t in lines(n4)), str(fake.shares.get("PixelCatWorkspace")))
        ai_calls("vm_deliver", {"checked": "x"})
        check("vm_deliver wants to know what was checked", "say what you checked" in last_tool())
        ai_calls("vm_deliver", {"checked": "opened it and read it through"})
        from pixelcat import paths as _paths

        backups = list((_paths.data_dir() / "backups").glob("*report.md"))
        check("...delivered into the workspace without a card; the old file is in the backups",
              chat._confirm_cb is None and (ws / "report.md").read_text(encoding="utf-8").startswith("# Report")
              and backups and "Delivered 1 file" in last_tool(), last_tool()[:160])
        cards = [m.text for m in chat.msgs if m.role == "files"]
        page = chat._files_html(cards[-1], 2, 11) if cards else ""
        check("...and the delivered work shows as a file card: Open, Show in folder, Copy, Save as",
              bool(cards) and "report.md" in page and all(f"pcfile:{a}/" in page for a in ("open", "show", "copy", "save")),
              cards[-1][:120] if cards else "no card")
        (_paths.data_dir()).mkdir(parents=True, exist_ok=True)
        (_paths.data_dir() / "keys.dat").exists() or (_paths.data_dir() / "keys.dat").write_bytes(b"x")
        ai_calls("share_files", {"paths": ["C:\\Cat\\files\\plan.md", str(_paths.data_dir() / "keys.dat"),
                                           "C:\\Cat\\downloads\\setup.exe"], "note": "Your Lisbon plan"})
        res = last_tool()
        page = chat._files_html([m.text for m in chat.msgs if m.role == "files"][-1], 2, 11)
        exe_key = chat._file_keys.get(str(pet.vm.spaces.folder(sp.id) / "downloads" / "setup.exe"), "?")
        check("share_files: a VM path (C:\\Cat\\...) is shown from the VM space on the PC; Pixel Cat's own data is "
              "never handed out; a program gets no Open (only show, copy, save)",
              "plan.md" in page and "Your Lisbon plan" in page and "Pixel Cat's own data" in res
              and "keys.dat" not in page and f"pcfile:open/{exe_key}" not in page and f"pcfile:copy/{exe_key}" in page,
              res[:200])
        end()
        pet.set_workspace(None)

        # ---------------------------------------------------------------- crash: repaired, the user told
        n5 = len(chat.msgs)
        told.clear()
        fake.kill_agent()
        ok = pump(lambda: any("My VM is back" in t for t in lines(n5)), 60)
        check("the agent crashed: the user is told at once, the cat starts it again inside - the VM keeps running",
              ok and any("stopped answering" in t for t in lines(n5)) and fake.agent_runs == 1 and fake.resets == 0
              and any("stopped answering" in t for _h, t in told), str(lines(n5))[:300])
        ai_calls("read_file", {"path": "files/plan.md"})
        check("...and the next step works", "Alfama" in last_tool(), last_tool()[:200])
        end()

        # ---------------------------------------------------------------- broken: the options
        n6 = len(chat.msgs)
        starts = fake.starts
        fake.restarts_agent, fake.fail_starts = False, 1
        vbm.BOOT_TIMEOUT = 5.0
        fake.kill_agent()
        ok = pump(lambda: chat._choice_cb is not None, 90)
        labels = [b.text() for b in chat._choice_btns]
        check("it stays broken (the agent, a reset and a fresh start fail): the user is told and gets the options",
              ok and any("doesn't work any more" in t for t in lines(n6)) and fake.resets == 1
              and fake.starts == starts + 1 and labels == ["TRY AGAIN", "FRESH VM SPACE", "WORK ON MY PC",
                                                           "TURN THE VM OFF"]
              and any("doesn't work any more" in t for _h, t in told),
              f"{labels} resets={fake.resets} starts={fake.starts - starts}")
        vbm.BOOT_TIMEOUT = 60.0
        pet.history.append({"role": "user", "content": "go on"})
        pet._begin_task()
        pet._tool_work_mode("vm", "test")
        pet._pending_calls = [{"name": "read_file", "arguments": {"path": "files/plan.md"}}]
        pet._had_results = False
        k = len(sent)
        pet._next_call()
        pump(lambda: len(sent) > k, 20)
        check("...meanwhile a VM step gets the reason (the AI can tell the user)", "broken" in last_tool(),
              last_tool()[:120])
        end()
        chat._chose("pc")
        app.processEvents()
        pet.saved.background_mode = True
        pet._begin_task()
        refused = ""
        try:
            pet._tool_work_mode("vm", "test")
        except Exception as exc:  # noqa: BLE001
            refused = str(exc)
        check("WORK ON MY PC: background mode on the PC instead - the AI can't pick the VM meanwhile (and is told why)",
              not pet._vm_choice_open() and pet._vm_skip and "work on the PC" in refused, refused)
        end()
        fake.restarts_agent = True
        pet._vm_menu("vm:start")
        ok = pump(lambda: pet.vm.state == "ready", 60)
        check("Settings -> Cat's VM -> Start it now: the VM is back", ok and not pet._vm_skip, pet.vm.state)

        # ---------------------------------------------------------------- close it, and a PC without VirtualBox
        n7 = len(chat.msgs)
        pet._vm_action("stop")
        ok = pump(lambda: pet.vm.state == "off" and any("My VM is paused" in t for t in lines(n7)), 30)
        check("Stop VM: saved to disk (the user told), the agent sleeps with it", ok and fake.vm["VMState"] == "saved"
              and (fake.proc is None or fake.proc.poll() is not None), str(lines(n7))[-200:])
        pet.vm._avail = None
        exe, fake.exe = fake.exe, None
        pet._begin_task()
        n8 = len(chat.msgs)
        open1 = pet._vm_choice_open()
        pet._vm_choice_open()
        new = lines(n8)
        refused = ""
        try:
            pet._tool_work_mode("vm", "test")
        except Exception as exc:  # noqa: BLE001
            refused = str(exc)
        check("no VirtualBox: no choice to make - background mode on the PC, said once (with what it takes); "
              "work_mode vm is refused with the reason",
              not open1 and len([t for t in new if "can't run right now" in t]) == 1 and "admin" in new[-1]
              and "isn't installed" in refused, str(new))
        check("...and the prompt doesn't promise a VM", "YOUR VM:" not in pet._prompt_extras())
        end()
        fake.exe = exe
        pet.vm._avail = None

        # ---------------------------------------------------------------- an agent that refuses to run
        def ensure_in_thread(sid: str) -> list:
            out: list = []

            def go() -> None:
                try:
                    pet.vm.ensure(sid, None)
                    out.append(None)
                except Exception as exc:  # noqa: BLE001
                    out.append(exc)
            threading.Thread(target=go, daemon=True).start()
            pump(lambda: bool(out), 60)
            return out

        fake.real_agent = True
        n10 = len(chat.msgs)
        got = ensure_in_thread(pet.vm.spaces.create("refused").id)
        pump(lambda: chat._choice_cb is not None, 10)
        check("an agent that refuses to run (not the cat's VM - no token): the start fails at once with the reason, "
              "the user is told and gets the options", bool(got) and isinstance(got[0], Exception)
              and "refused to run" in str(got[0]) and chat._choice_cb is not None
              and any("didn't start" in t for t in lines(n10)), str(got)[:200])
        fake.real_agent = False
        chat._chose("pc")
        pet._vm_skip = False
        pet.vm.reset_broken()

        # ---------------------------------------------------------------- the chat history and the menu
        sid = pet.vm_space
        pet._chat_sig = ""
        pet._store_chat()
        cid = pet._chat_id
        stored = pet.chats.load(cid) if hasattr(pet.chats, "load") else None
        pet.new_chat()
        check("a new chat has no VM space yet (it gets its own when it uses the VM)", pet.vm_space is None)
        pet.open_saved_chat(cid)
        app.processEvents()
        check("reopening the chat brings its VM space back", pet.vm_space == sid,
              f"{pet.vm_space} vs {sid} {bool(stored)}")
        items = pet._vm_items()
        keys = [i.key for i in items]
        size = next(i for i in items if i.key == "vm:size")
        check("Settings -> Cat's VM: on/off, sizes (BEST for this PC, custom), internet, clipboard, microphone, view, "
              "VM spaces, start, check - no kind to pick, no Windows Sandbox",
              {"vm:on", "vm:size", "vm:network", "vm:clipboard", "vm:microphone", "vm:view", "vm:spaces",
               "vm:check"} <= set(keys) and not {"vm:kind", "vm:enable", "vm:graphics"} & set(keys)
              and any(c.note == "BEST" for c in size.children) and size.children[-1].key == "vm:profile:custom",
              str(keys))
        pet._on_menu("vm:profile:low")
        pet._on_menu("vm:network")
        check("...choosing a size and switching the internet off are kept", pet.cfg.vm.profile == "low"
              and pet.cfg.vm.network is False)
        spaces = next(i for i in items if i.key == "vm:spaces").children
        check("...VM spaces: this chat's marked, any chat can use any space",
              any(c.note == "THIS CHAT" for c in spaces) and any(c.key == "vmspace:new" for c in spaces))
        pet._vm_menu("vmspace:new")
        check("...'Fresh VM space for this chat' (the old one stays)", pet.vm_space is None
              and pet.vm.spaces.get(sid) is not None)

        # ---------------------------------------------------------------- the agent never drives a real PC
        r = subprocess.run([PY, str(ROOT / "main.py"), "--vm-agent", str(TEST / "nolink")], capture_output=True,
                           env=dict(os.environ, PIXELCAT_INSTANCE="vmrefuse"), timeout=120)
        check("--vm-agent outside the cat's VM refuses to run (it could drive this PC)", r.returncode == 2,
              f"exit {r.returncode}")
    finally:
        try:
            pet._vm_timer.stop()
            pet.vm.stop()
        except Exception:  # noqa: BLE001
            pass
        fake.kill_agent()
        for j in ("Cat", "Workspace"):
            _unjunction(GUEST / j)
        srv.shutdown()
        pet.hub.shutdown()
    passed = sum(1 for _n, ok, _i in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
