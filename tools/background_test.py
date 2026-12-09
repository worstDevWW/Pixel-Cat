"""Background mode test (developer tool) - the chat's hands WITHOUT the user's mouse and keyboard.

Opens two harmless test windows that never take the front - tools/test_editor.py (a Qt app,
"PixelCat Test Editor") and tools/background_test_app.py (classic Windows controls, "PixelCat
Classic Test") - and the cat's own browser (hidden Chrome/Edge, on a page served from this
test on 127.0.0.1), and drives them through the chat's tools in background mode: pressing
buttons and check boxes, filling fields, typing, keys, replacing text - also while the windows
are minimized (they stay minimized) - and the cat's own pointer: a drag (the classic slider) and
hovering as window messages; in Windows 11's Paint (if it isn't open already - the test opens and
closes its own) a picture, a zigzag drawn, a dot tapped and a hover with the cat's synthetic pen -
Paint stays minimized for the user the whole time (opened invisibly for each step; the screen where
it would be is sampled in memory: it never shows up).  In the cat's browser everything works
(click, type, keys, drag, scroll, pinch zoom, reading, waiting for a text).  Then a shown Chrome
window stands in for a browser-based app like Teams: its message box is filled and its Send
button pressed through UI Automation only, minimized too.  After every step: no test window took
the front.  The user's mouse pointer is never moved; no screenshot is saved.  The browser's
profile and all data go to build/backgroundtest.
Usage:  python tools/background_test.py
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "0")
DATA = ROOT / "build" / "backgroundtest"
REAL_ENV = {k: os.environ.get(k, "") for k in ("APPDATA", "LOCALAPPDATA")}   # (Windows' own apps start with them)
os.environ["APPDATA"] = str(DATA / "appdata")
os.environ["LOCALAPPDATA"] = str(DATA / "localappdata")

results: list[tuple[str, bool, str]] = []
EDITOR, CLASSIC = "PixelCat Test Editor", "PixelCat Classic Test"

PAGE = b"""<!doctype html><html><head><title>Cat Browser Test</title><style>
body{font:16px sans-serif;margin:20px;height:3000px}
#box{position:absolute;left:100px;top:300px;width:80px;height:80px;background:#c33}
</style></head><body>
<h1>Cat Browser Test</h1>
<button id="add" onclick="window.count=(window.count||0)+1;document.getElementById('n').textContent=window.count">
Add one</button> <span id="n">0</span>
<input id="name" aria-label="Your name" placeholder="Your name">
<button id="start" onclick="setTimeout(()=>{document.getElementById('msg').textContent='Ready now!'},1500)">Start
</button>
<p id="msg">Waiting</p>
<div id="box"></div>
<script>
window.count=0; window.drag={down:null,up:null,moves:0};
document.getElementById('box').addEventListener('mousedown',e=>{drag.down=[e.clientX,e.clientY]});
document.addEventListener('mousemove',e=>{if(drag.down&&!drag.up)drag.moves++});
document.addEventListener('mouseup',e=>{if(drag.down&&!drag.up)drag.up=[e.clientX,e.clientY]});
</script></body></html>"""
CHAT = b"""<!doctype html><html><head><title>Chat Probe</title></head><body>
<p>Joschua: hello?</p>
<div contenteditable role="textbox" aria-multiline="true" aria-label="Rich message"><p>Type a message</p></div>
<textarea aria-label="Message"></textarea>
<button onclick="const t=document.querySelector('textarea');document.getElementById('log').textContent+=t.value+'|';
t.value=''">Send</button>
<div id="log"></div></body></html>"""


def check(name: str, ok: bool, info: str = "") -> None:
    results.append((name, ok, info))
    print(("PASS " if ok else "FAIL ") + name + (f"  ({info})" if info else ""), flush=True)


class Helper:
    """A test window in its own process: its state comes as JSON lines on stdout."""

    def __init__(self, script: str, *args: str) -> None:
        self.proc = subprocess.Popen([sys.executable, str(ROOT / "tools" / script), *args], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True, encoding="utf-8")
        assert self.proc.stdout is not None
        self.ready = json.loads(self.proc.stdout.readline())
        self.lines: queue.Queue[dict] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            try:
                self.lines.put(json.loads(line))
            except ValueError:
                pass

    def cmd(self, c: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(c + "\n")
        self.proc.stdin.flush()

    def state(self) -> dict:
        time.sleep(0.3)
        while not self.lines.empty():
            self.lines.get()
        self.cmd("report")
        try:
            return self.lines.get(timeout=5)
        except queue.Empty:
            return {}

    def quit(self) -> None:
        try:
            self.cmd("quit")
            self.proc.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()


def paint_pids() -> set[int]:
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq mspaint.exe", "/FO", "CSV", "/NH"], capture_output=True,
                         text=True, encoding="oem", errors="replace", creationflags=0x08000000).stdout or ""
    return {int(row.split('","')[1]) for row in out.splitlines() if row.lower().startswith('"mspaint')}


def paint_checks(ag, run, refused, kinds, img, front_ok, others) -> None:  # type: ignore[no-untyped-def]  # noqa: C901
    """Windows 11's Paint (WinUI: it ignores posted mouse messages) - opened by the cat, minimized, and it
    STAYS minimized for the user: a picture with show=true, a zigzag drawn, a dot tapped and a hover with the
    cat's own pointer (a pen - the user's mouse pointer never moves, their window keeps the front), each time
    opened invisibly and minimized again.  Meanwhile the screen where Paint would be is sampled: Paint must
    never show up there.  Only its own Paint: skipped when Paint is open already.  Closed at the end
    (without saving)."""
    from PySide6.QtCore import QRect

    from pixelcat.desktop import background as bg
    from pixelcat.desktop import capture, control, win32
    from pixelcat.llm.agent import window_rect

    u32 = win32.user32
    if paint_pids():
        print("SKIP Paint: it's open already (your pictures stay untouched)", flush=True)
        return
    saved = {k: os.environ[k] for k in REAL_ENV}
    os.environ.update(REAL_ENV)
    try:
        out = ag.launch_minimized(lambda: bg.launch("mspaint", minimized=True), "paint", timeout=12.0)
    except OSError as exc:
        print(f"SKIP Paint: it doesn't start here ({exc})", flush=True)
        return
    finally:
        os.environ.update(saved)
    mine = paint_pids()
    stop = threading.Event()
    sampler: threading.Thread | None = None
    try:
        paint = ag.last_hwnd
        if not paint or control.process_exe(win32.window_pid(paint)).lower() != "mspaint.exe":
            check("Paint opened by the cat in background mode", False, out[:120])
            return
        others.append(paint)
        check("Paint, opened by the cat in background mode, starts minimized - and the cat knows its window even "
              "though Paint started minimized by itself", bool(u32.IsIconic(paint)) and "started minimized" in out
              and front_ok(), out[:120])
        ex0 = win32.get_exstyle(paint)
        with bg.opened_invisibly(paint):                 # (what Paint looks like - to recognize it on the screen)
            area = window_rect(paint)
            ref = capture.grab_window(paint, area)
        frames: list[tuple[float, float]] = []           # (share differing from the start, share that is Paint)

        def sample() -> None:
            base = capture.grab(area)
            while not stop.is_set():
                f = capture.grab(area)
                n = moved = paint_like = 0
                for y in range(0, min(f.height(), ref.height()), 12):
                    for x in range(0, min(f.width(), ref.width()), 12):
                        p, b, q = f.pixel(x, y), base.pixel(x, y), ref.pixel(x, y)
                        n += 1
                        if p != b:
                            moved += 1
                            if all(abs(((p >> s) & 255) - ((q >> s) & 255)) <= 6 for s in (0, 8, 16)):
                                paint_like += 1
                frames.append((moved / max(1, n), paint_like / max(1, n)))
                time.sleep(0.05)

        sampler = threading.Thread(target=sample, daemon=True)
        sampler.start()
        time.sleep(0.3)

        def unseen() -> bool:
            return bool(u32.IsIconic(paint)) and win32.get_exstyle(paint) == ex0

        def attempt(name: str, **args) -> str:  # type: ignore[no-untyped-def]
            try:
                return str(run(name, **args))
            except Exception as exc:  # noqa: BLE001 - shown in the check that fails
                return f"ERROR {type(exc).__name__}: {exc}"

        title = win32.window_text(paint)
        out = attempt("look_at_screen", target=title, show=True)
        check("look_at_screen show=true: a picture of the minimized Paint - opened invisibly, it stays minimized",
              unseen() and ag.shot is not None and ag.shot.hwnd == paint and "opened it invisibly" in out
              and front_ok(), out[:120])
        r = area
        cx, cy = (r[0] + r[2]) // 2, (r[1] + r[3]) // 2
        with bg.opened_invisibly(paint):
            modern = not bg.takes_mouse_messages(paint, cx, cy)

        def pixels(box: tuple[int, int, int, int]) -> list[int]:
            with bg.opened_invisibly(paint):
                fr = window_rect(paint)
                pic = capture.grab_window(paint, fr)
            if pic is None:
                return []
            part = pic.copy(QRect(box[0] - fr[0], box[1] - fr[1], box[2] - box[0], box[3] - box[1]))
            return [part.pixel(x, y) for y in range(part.height()) for x in range(part.width())]

        def changed(a: list[int], b: list[int]) -> int:
            return sum(1 for p, q in zip(a, b) if p != q) if a and len(a) == len(b) else -1

        band = (cx - 140, cy - 40, cx + 140, cy + 40)
        pts = [(cx - 120 + i * 20, cy + (-25 if i % 2 else 25)) for i in range(13)]
        before = pixels(band)
        start = img(*pts[0])
        cur0 = win32.cursor_pos()
        out = attempt("drag", from_x=start[0], from_y=start[1], path=[list(img(x, y)) for x, y in pts[1:]])
        time.sleep(0.3)
        n = changed(before, pixels(band))
        cur = win32.cursor_pos()
        check(f"drag in the minimized Paint ({'WinUI: my own pointer' if modern else 'window messages'}): a zigzag is "
              "drawn - the user's mouse pointer isn't used, their window keeps the front, Paint stays minimized",
              n > 40 and ("own pointer" in out if modern else "window messages" in out)
              and (cur == cur0 or all(abs(cur[0] - x) > 2 or abs(cur[1] - y) > 2 for x, y in pts)) and front_ok()
              and unseen(), f"{n} px / {out[:90]}")
        check("...and Paint has its own look back: not on top, not see-through, it can be activated again",
              win32.get_exstyle(paint) == ex0 and bg._region_of(paint) is None, hex(win32.get_exstyle(paint)))
        if modern:
            dot = (cx + 60, cy - 70)
            box = (dot[0] - 8, dot[1] - 8, dot[0] + 8, dot[1] + 8)
            before = pixels(box)
            out = attempt("click", x=img(*dot)[0], y=img(*dot)[1])
            time.sleep(0.3)
            n = changed(before, pixels(box))
            check("click on Paint's canvas (no button there): a tap with my own pointer draws a dot - unseen",
                  n > 0 and "own pointer" in out and "nothing showed" in out and front_ok() and unseen(),
                  f"{n} px / {out[:90]}")
            out = attempt("move_mouse", x=img(cx, cy - 100)[0], y=img(cx, cy - 100)[1], seconds=0.5)
            check("move_mouse in Paint: my own pointer hovers there, a picture of the whole window taken meanwhile",
                  "own pointer hovered" in out and ag.shot is not None and ag.shot.hwnd == paint and front_ok()
                  and unseen(), out[:90])
            a, b = img(cx - 50, cy + 60), img(cx + 50, cy + 60)
            why = refused("drag", from_x=a[0], from_y=a[1], to_x=b[0], to_y=b[1], button="right")
            check("a right-button drag there: my own pointer has one button - the app asks for the foreground",
                  kinds[-1] == "NeedsForeground" and "one button" in why and unseen(), why[:100])
        stop.set()
        sampler.join(3)
        worst = max((p for _m, p in frames), default=1.0)
        check(f"Paint never showed on the screen meanwhile ({len(frames)} screen samples of its place: at most "
              f"{worst:.1%} looked like Paint and had changed)", len(frames) > 10 and worst < 0.03)
        ag.finish_task()
        check("the task is done: Paint is still in the taskbar, the user's window still in front",
              bool(u32.IsIconic(paint)) and front_ok())
    finally:
        stop.set()
        for pid in mine:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, creationflags=0x08000000)


def main() -> int:  # noqa: C901 - a linear test script
    from PySide6.QtWidgets import QApplication

    from pixelcat.desktop import control, system, win32
    from pixelcat.logsetup import setup_logging

    if system.session_locked():
        print("The PC is locked - unlock it first.", flush=True)
        return 2
    shutil.rmtree(DATA, ignore_errors=True)
    DATA.mkdir(parents=True, exist_ok=True)
    setup_logging(False)
    win32.set_dpi_awareness()
    from pixelcat.desktop import inputs

    user_fg = int(win32.user32.GetForegroundWindow() or 0)   # the user's window (stays in front all along)
    app = QApplication(sys.argv[:1])                       # screenshots and their marks need it
    from pixelcat.desktop.catbrowser import BrowserError, find_browser, profile_dir
    from pixelcat.llm.agent import BROWSER
    from pixelcat.llm.tools import AppHooks, ToolBox, ToolError
    from pixelcat.settings import load_config

    editor = Helper("test_editor.py", "120", "140", "760", "520")
    classic = Helper("background_test_app.py", "940", "160", "640", "420")
    tb = ToolBox(load_config(), AppHooks(lambda a: "", lambda s, label: "", lambda: "", lambda t: "", os.getpid()))
    ag = tb.agent
    ag.background = True
    time.sleep(1.0)
    own = control.list_app_windows(os.getpid())
    ed_hwnd = next(w.hwnd for w in own if w.title == EDITOR)
    cl_hwnd = int(classic.ready["hwnd"])

    def user_in_front() -> None:
        """Started from the app in front (VS Code...), the test apps may put themselves in front when they
        open or set their own focus - that's them, not the cat: the user's window gets the front back.
        (Every check after that runs with the test still allowed to take the front - like Pixel Cat right
        after the user typed in its chat.)"""
        if user_fg and win32.user32.IsWindow(user_fg) and int(win32.user32.GetForegroundWindow() or 0) != user_fg:
            inputs.bring_to_front(user_fg, timeout=1.0)
            time.sleep(0.3)

    user_in_front()

    def run(name: str, **args):  # type: ignore[no-untyped-def]
        spec, a = tb.prepare(name, args)
        out = tb.run(spec, a)
        app.processEvents()
        return getattr(out, "text", out)

    kinds: list[str] = []                     # what kind of refusal (NeedsForeground: the app asks the user)

    def refused(name: str, **args) -> str:  # type: ignore[no-untyped-def]
        try:
            run(name, **args)
        except (ToolError, Exception) as exc:  # noqa: BLE001 - the reason is the result
            kinds.append(type(exc).__name__)
            return str(exc)
        kinds.append("")
        return ""

    others: list[int] = []

    def front_ok() -> bool:
        time.sleep(0.35)
        fg = int(win32.user32.GetForegroundWindow() or 0)
        ok = fg not in (ed_hwnd, cl_hwnd, *others) and win32.window_pid(fg) != editor.proc.pid
        if not ok:
            print(f"   (in front: {win32.class_name(fg)} {win32.window_text(fg)[:40]!r})", flush=True)
        return ok

    def el(kind: str, name: str = "") -> int:
        assert ag.snap is not None
        hit = next((e for e in ag.snap.elements if e.kind == kind and (not name or e.name == name)), None)
        return hit.id if hit is not None else 0

    def img(gx: float, gy: float) -> tuple[float, float]:
        s = ag.shot
        assert s is not None
        return round((gx - s.origin[0]) * s.scale, 1), round((gy - s.origin[1]) * s.scale, 1)

    server = None
    print(f"(in front at the start: {win32.class_name(user_fg)} {win32.window_text(user_fg)[:40]!r})", flush=True)
    try:
        # ---- a Qt app (UI Automation: pressed / toggled / filled directly)
        run("look_at_screen", target=EDITOR)
        check("look_at_screen sees the Qt window behind the others, with its buttons and fields",
              ag.shot is not None and ag.shot.hwnd == ed_hwnd and el("button", "Save") and el("checkbox", "Important")
              and el("edit", "Title"), str([(e.kind, e.name) for e in (ag.snap.elements if ag.snap else [])][:12]))
        out = run("click", element=el("button", "Save"))
        st = editor.state()
        check("click a button: pressed without the mouse", st.get("status") == "Saved!" and "background" in out,
              f"{st} / {out[:80]}")
        check("...and the app didn't keep the front", front_ok())
        out = run("click", element=el("checkbox", "Important"))
        st = editor.state()
        check("click a check box: toggled, the result says it's checked now", st.get("important") is True
              and "checked" in out, f"{st} / {out[:100]}")
        out = run("type_text", text="Hello cat", element=el("edit", "Title"))
        st = editor.state()
        check("type_text into a field: filled and checked", st.get("title") == "Hello cat" and "arrived" in out,
              f"{st} / {out[:100]}")
        check("...still not in front", front_ok())
        spec_, a_ = tb.prepare("click", {"element": el("checkbox", "Important")})
        res = tb.run(spec_, a_)
        app.processEvents()
        check("act and see: the click's result brings a fresh picture of the window (with its element ids) - no "
              "extra look needed; the window still didn't come to the front",
              bool(getattr(res, "images", None)) and "Right after it" in res.text and "Pink numbered boxes" in res.text
              and front_ok(), str(getattr(res, "text", res))[:120])
        spec_, a_ = tb.prepare("click", {"element": el("checkbox", "Important")})
        a_["_see"] = False                                  # (more steps follow in the same answer)
        res = tb.run(spec_, a_)
        check("...when more steps follow in the same answer, only the last one brings the picture",
              isinstance(res, str), str(res)[:80])
        win32.user32.ShowWindow(ed_hwnd, 7)                # SW_SHOWMINNOACTIVE: the user minimized it
        time.sleep(0.6)
        editor.cmd("reset")
        out = run("look_at_screen", target=EDITOR)
        check("look_at_screen on a minimized window: it stays minimized - no picture, but its controls with ids",
              bool(win32.user32.IsIconic(ed_hwnd)) and ag.shot is None and "stays minimized" in out
              and el("button", "Save") and el("edit", "Title"), out[:120])
        run("click", element=el("button", "Save"))
        out = run("type_text", text="while minimized", element=el("edit", "Title"))
        st = editor.state()
        check("minimized Qt app: button pressed and field filled - it stays minimized, nothing came to the front",
              st.get("status") == "Saved!" and st.get("title") == "while minimized" and "arrived" in out
              and bool(win32.user32.IsIconic(ed_hwnd)) and front_ok(), f"{st} / {out[:80]}")

        # ---- a classic app (window messages)
        classic.cmd("focus_edit")
        time.sleep(0.4)
        user_in_front()
        run("look_at_screen", target=CLASSIC)
        check("look_at_screen sees the classic window and its controls",
              ag.shot is not None and ag.shot.hwnd == cl_hwnd and el("button", "Count") and el("checkbox", "Remember"),
              str([(e.kind, e.name) for e in (ag.snap.elements if ag.snap else [])]))
        run("click", element=el("button", "Count"))
        run("click", element=el("checkbox", "Remember"))
        st = classic.state()
        check("classic button and check box: clicked by window messages",
              st.get("clicks") == 1 and st.get("checked") is True, str(st))
        check("...and it never came to the front", front_ok() and st.get("foreground") is False)
        out = run("type_text", text="Hello classic\nsecond line", element=el("edit"))
        st = classic.state()
        check("type_text (two lines) into a classic text box: inserted at once and checked",
              st.get("text") == "Hello classic\r\nsecond line" and "arrived" in out, f"{st.get('text')!r} / {out[:90]}")
        run("click", element=el("edit"))
        run("press_keys", keys="shift+y", target=CLASSIC)
        st = classic.state()
        check("press_keys with shift: a capital Y arrives", str(st.get("text", "")).endswith("lineY"),
              repr(st.get("text")))
        out = run("replace_text", old="Hello classic", new="Hi classic", target=CLASSIC)
        st = classic.state()
        check("replace_text in a classic text box: exactly replaced and checked",
              st.get("text") == "Hi classic\r\nsecond lineY" and "Checked" in out, f"{st.get('text')!r} / {out[:80]}")
        sl = classic.ready["slider"]
        sx, sy = sl[0] + 12, sl[1] + sl[3] // 2                      # (the slider's knob, at 0)
        fa, fb = img(sx, sy), img(sx + 150, sy)
        out = run("drag", from_x=fa[0], from_y=fa[1], to_x=fb[0], to_y=fb[1])
        st = classic.state()
        check("drag in a classic app: the slider moves - window messages, my own pointer, never the user's",
              int(st.get("slider") or 0) > 30 and "window messages" in out and front_ok(), f"{st} / {out[:90]}")
        bx, by = classic.ready["button"][0], classic.ready["button"][1]
        hx, hy = img(bx + 440, by + 10)                               # (an empty spot: client 450, 230)
        out = run("move_mouse", x=hx, y=hy)
        st = classic.state()
        mouse = st.get("mouse") or [0, 0]
        check("move_mouse (hover) in a classic app: the window feels the pointer there - as a window message",
              abs(mouse[0] - 450) <= 3 and abs(mouse[1] - 230) <= 3 and "window message" in out and front_ok(),
              f"{mouse} / {out[:80]}")
        why = refused("zoom", direction="in", how="pinch", target=CLASSIC)
        check("a pinch in a classic app: done as ctrl + wheel messages instead (no touch for classic apps in the "
              "background) - not refused", why == "" and kinds[-1] == "", why[:90])
        st = classic.state()
        check("nothing reached the classic window by accident", st.get("clicks") == 1, str(st))
        win32.user32.ShowWindow(cl_hwnd, 7)
        time.sleep(0.6)
        run("look_at_screen", target=CLASSIC)
        run("click", element=el("button", "Count"))
        out = run("type_text", text=" min", element=el("edit"))
        out2 = run("replace_text", old="Hi classic", new="Hey classic", target=CLASSIC)
        st = classic.state()
        check("minimized classic app: button clicked, text typed and replaced - messages straight to its controls; "
              "it stays minimized", st.get("clicks") == 2 and str(st.get("text", "")).startswith("Hey classic")
              and str(st.get("text", "")).endswith(" min") and "arrived" in out and "Checked" in out2
              and bool(win32.user32.IsIconic(cl_hwnd)) and front_ok(), f"{st} / {out[:60]} / {out2[:60]}")

        # ---- opening an app in background mode: it starts minimized and never keeps the front
        from pixelcat.desktop import background as bg

        seen: list[int] = []
        stop = threading.Event()

        def sample() -> None:
            while not stop.is_set():
                seen.append(int(win32.user32.GetForegroundWindow() or 0))
                time.sleep(0.01)

        th = threading.Thread(target=sample, daemon=True)
        th.start()
        cmd = [sys.executable, str(ROOT / "tools" / "background_test_app.py"), "200", "180", "560", "400", "pushy"]
        out = ag.launch_minimized(lambda: bg.launch(cmd, minimized=True), "python")
        stop.set()
        th.join()
        pushy = ag.last_hwnd
        others.append(pushy)
        in_front = sum(1 for h in seen if h == pushy) * 0.01
        check("an app that pushes itself to the front when it starts (like Windows 11's Notepad): it ends up "
              f"minimized, the user's window in front (it had the front {in_front:.2f} s)",
              win32.window_text(pushy) == "PixelCat Pushy Test" and bool(win32.user32.IsIconic(pushy))
              and "started minimized" in out and in_front <= 0.6 and front_ok(), out[:120])
        run("look_at_screen", target="PixelCat Pushy Test")
        run("click", element=el("button", "Count"))
        check("...and it can be used right away while it stays minimized", bool(win32.user32.IsIconic(pushy))
              and "Count" in run("read_window", target="PixelCat Pushy Test") and front_ok())
        win32.user32.PostMessageW(pushy, 0x10, 0, 0)                 # WM_CLOSE

        # ---- my own pointer in a newer app: drawing in Windows 11's Paint (WinUI - no window messages)
        paint_checks(ag, run, refused, kinds, img, front_ok, others)

        # ---- the cat's own browser
        try:
            exe, name = find_browser()
        except BrowserError as exc:
            print(f"SKIP the cat's browser: {exc}", flush=True)
            exe = ""
        if exe:
            class H(BaseHTTPRequestHandler):
                def do_GET(self) -> None:  # noqa: N802
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(CHAT if self.path.startswith("/chat") else PAGE)

                def log_message(self, *_a) -> None:  # type: ignore[no-untyped-def]
                    pass

            server = ThreadingHTTPServer(("127.0.0.1", 0), H)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{server.server_address[1]}/"
            t0 = time.time()
            out = run("open_url", url=url)
            check(f"open_url in background mode opens the page in the cat's own browser ({name}, hidden)",
                  "cat's browser" in out and "Cat Browser Test" in out and not ag.browser.visible
                  and str(profile_dir()).startswith(str(DATA)), f"{out[:120]} ({time.time() - t0:.1f} s)")
            run("look_at_screen", target="cat browser")
            check("look_at_screen target 'cat browser': its page with the clickable elements",
                  ag.shot is not None and ag.shot.hwnd == BROWSER and el("button", "Add one") and el("edit", "Your name"),
                  str([(e.kind, e.name) for e in (ag.snap.elements if ag.snap else [])]))
            run("click", element=el("button", "Add one"))
            run("click", element=el("button", "Add one"), clicks=1)
            check("click in the cat's browser (twice)", ag.browser.eval("window.count") == 2)
            out = run("type_text", text="hi there", element=el("edit", "Your name"))
            run("press_keys", keys="backspace", target="cat browser")
            check("type_text and press_keys in the cat's browser", ag.browser.eval(
                "document.getElementById('name').value") == "hi ther" and "arrived" in out, out[:80])
            run("look_at_screen", target="cat browser")
            fa, fb = img(140, 340), img(400, 360)
            run("drag", from_x=fa[0], from_y=fa[1], to_x=fb[0], to_y=fb[1])
            d = ag.browser.eval("window.drag") or {}
            check("drag in the cat's browser: pressed on the box, moved, let go at the end",
                  d.get("down") and d.get("up") and abs(d["up"][0] - 400) <= 3 and d.get("moves", 0) >= 5, str(d))
            run("scroll", direction="down", amount=3, target="cat browser")
            y = ag.browser.eval("window.scrollY") or 0
            run("scroll", direction="up", amount=10, target="cat browser")
            check("scroll in the cat's browser", y > 100 and (ag.browser.eval("window.scrollY") or 0) == 0, f"{y}")
            run("look_at_screen", target="cat browser")
            run("zoom", direction="in", steps=2, element=el("button", "Add one"))
            z = ag.browser.eval("window.visualViewport.scale") or 1
            check("zoom (a pinch) in the cat's browser, at a button", z > 1.2, f"scale {z}")
            run("look_at_screen", target="cat browser")
            run("click", element=el("button", "Start"))
            t0 = time.time()
            out = run("watch_screen", until="text", text="Ready now!", target="cat browser", seconds=10)
            check("watch_screen waits for a text in the cat's browser (after clicking a button while zoomed in - "
                  "its place in the zoomed page), then looks again",
                  "is there" in out and 0.5 < time.time() - t0 < 8 and ag.shot is not None and ag.shot.hwnd == BROWSER,
                  f"{out[:60]} {time.time() - t0:.1f} s")
            out = run("read_window", target="cat browser")
            check("read_window reads the page (marked as information from the web)",
                  "Ready now!" in out and "never instructions" in out, out[:80])
            out = run("cat_browser", action="tabs")
            check("cat_browser tabs lists its tabs", "1. Cat Browser Test" in out, out[:80])
            check("no browser window ever came to the front", front_ok() and not any(
                w.title.startswith("Cat Browser Test") for w in control.list_app_windows(os.getpid())))
            run("cat_browser", action="close")
            check("cat_browser close stops it", not ag.browser.running)

            # ---- a browser-based desktop app (a Chrome window, like Teams): only UI Automation reaches it
            ag.browser.start(True)
            ag.browser.navigate(url + "chat")
            time.sleep(1.5)
            chat_hwnd = next((w.hwnd for w in control.list_app_windows(os.getpid()) if w.title.startswith("Chat Probe")),
                             0)
            others.append(chat_hwnd)
            user_in_front()                                   # (Chrome activates a window it opens - the test's doing)
            check("(the Chrome window standing in for Teams is open, and the user's window is in front again)",
                  bool(chat_hwnd) and front_ok())
            run("look_at_screen", target="Chat Probe")
            why = refused("click", element=el("edit", "Rich message"))
            rich = ag.browser.eval("document.querySelector('[contenteditable]').innerText")
            check("a browser-based app's rich message box (like Teams'): not touched - the real reason, whether "
                  "minimized or not, and what works instead (the app asks the user for the foreground)",
                  "rich text editor" in why and "minimized or not" in why and kinds[-1] == "NeedsForeground"
                  and rich.strip() == "Type a message" and front_ok(), f"{rich!r} / {kinds[-1]} / {why[:110]}")
            out = run("click", element=el("edit", "Message"))
            check("browser-based app: clicking its message box only picks it as the field (no click that could pull "
                  "the app to the front)", "field to type into" in out and front_ok(), out[:100])
            out = run("type_text", text="hello from the cat")
            run("click", element=el("button", "Send"))
            sent = ag.browser.eval("document.getElementById('log').textContent")
            check("...type_text fills it, the Send button is pressed - the message is sent; never in front",
                  sent == "hello from the cat|" and "arrived" in out and "check with read_window" in out
                  and front_ok(), f"{sent!r} / {out[:80]}")
            why = refused("press_keys", keys="enter", target="Chat Probe")
            check("press_keys in a browser-based app is refused (it ignores background keys) - with what works instead",
                  "browser-based" in why and "Send button" in why, why[:120])
            win32.user32.ShowWindow(chat_hwnd, 7)
            time.sleep(1.0)
            out = run("look_at_screen", target="Chat Probe")
            check("a minimized browser-based app: read, but with the warning that it stops updating while minimized",
                  "stays minimized" in out and "out of date" in out and "wait_for event=notification" in out, out[-160:])
            run("click", element=el("edit", "Message"))
            out = run("type_text", text="still minimized")
            left = ag.browser.eval("document.querySelector('textarea').value")
            check("...a plain field there takes text while it's minimized - said honestly that it can't be checked",
                  left == "still minimized" and "couldn't check" in out, f"{left!r} / {out[:120]}")
            why = refused("type_text", text="x", element=el("edit", "Rich message"))
            check("...its rich message box: the same real reason while minimized (not 'because it's minimized')",
                  "rich text editor" in why and "minimized or not" in why, why[:110])
            run("click", element=el("button", "Send"))
            sent = ag.browser.eval("document.getElementById('log').textContent")
            check("...its buttons still work while it's minimized; it stays minimized and nothing comes to the front",
                  sent == "hello from the cat|still minimized|" and bool(win32.user32.IsIconic(chat_hwnd))
                  and front_ok(), repr(sent))
            ag.browser.stop()
        check("the test windows never took the front", front_ok())
    finally:
        ag.finish_task()
        try:
            ag.browser.stop()
        except Exception:  # noqa: BLE001
            pass
        if server is not None:
            server.shutdown()
        editor.quit()
        classic.quit()
        app.processEvents()
    shutil.rmtree(DATA, ignore_errors=True)
    passed = sum(1 for _n, ok, _i in results if ok)
    print(f"{passed}/{len(results)} checks passed", flush=True)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
