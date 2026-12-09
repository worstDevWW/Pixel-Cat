"""The cat's eyes and hands on its Linux VM - from OUTSIDE, through VirtualBox.

No agent runs inside the Linux VM.  The cat sees its screen (VirtualBox takes the picture), uses ITS
mouse and keyboard (VirtualBox's virtual devices - never the user's) and starts programs in it through
the Guest Additions.  The VM's screen is 1600x900, so the x/y the AI reads off a picture are the VM's
own pixels.  The keyboard layout inside is US (the setup picks it), so text is typed as US key presses;
other characters go through GTK's Unicode entry (ctrl+shift+u).

Apps the user knows from Windows have Linux counterparts (``LINUX_APPS``): asked for Paint, the cat
opens a drawing app that's there - and says so (``notice``: the app tells the user in the chat and
with a notification).  When none is installed, the AI is told which one to install (vm_install).
"""
from __future__ import annotations

import logging
import re
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator

from .vbox import LINUX_HOME, LINUX_SPACE, LINUX_WORKSPACE, Console, VBoxError

log = logging.getLogger(__name__)

# US keyboard, scan code set 1 ------------------------------------------------------------
_SC: dict[str, int] = {
    "esc": 0x01, "1": 0x02, "2": 0x03, "3": 0x04, "4": 0x05, "5": 0x06, "6": 0x07, "7": 0x08, "8": 0x09, "9": 0x0A,
    "0": 0x0B, "-": 0x0C, "=": 0x0D, "backspace": 0x0E, "tab": 0x0F, "q": 0x10, "w": 0x11, "e": 0x12, "r": 0x13,
    "t": 0x14, "y": 0x15, "u": 0x16, "i": 0x17, "o": 0x18, "p": 0x19, "[": 0x1A, "]": 0x1B, "enter": 0x1C,
    "ctrl": 0x1D, "a": 0x1E, "s": 0x1F, "d": 0x20, "f": 0x21, "g": 0x22, "h": 0x23, "j": 0x24, "k": 0x25, "l": 0x26,
    ";": 0x27, "'": 0x28, "`": 0x29, "shift": 0x2A, "\\": 0x2B, "z": 0x2C, "x": 0x2D, "c": 0x2E, "v": 0x2F,
    "b": 0x30, "n": 0x31, "m": 0x32, ",": 0x33, ".": 0x34, "/": 0x35, "alt": 0x38, "space": 0x39, "capslock": 0x3A,
    "f1": 0x3B, "f2": 0x3C, "f3": 0x3D, "f4": 0x3E, "f5": 0x3F, "f6": 0x40, "f7": 0x41, "f8": 0x42, "f9": 0x43,
    "f10": 0x44, "f11": 0x57, "f12": 0x58,
}
_EXT: dict[str, int] = {"up": 0x48, "down": 0x50, "left": 0x4B, "right": 0x4D, "home": 0x47, "end": 0x4F,
                        "pageup": 0x49, "pagedown": 0x51, "insert": 0x52, "delete": 0x53, "win": 0x5B, "menu": 0x5D}
_SHIFTED = {"!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8", "(": "9", ")": "0",
            "_": "-", "+": "=", "{": "[", "}": "]", "|": "\\", ":": ";", '"': "'", "~": "`", "<": ",", ">": ".",
            "?": "/"}
_ALIASES = {"return": "enter", "escape": "esc", "del": "delete", "pgup": "pageup", "pgdn": "pagedown",
            "page_up": "pageup", "page_down": "pagedown", "super": "win", "windows": "win", "meta": "win", "cmd": "win",
            "control": "ctrl", "strg": "ctrl", "option": "alt", "spacebar": "space", "bksp": "backspace",
            "ins": "insert", "arrowup": "up", "arrowdown": "down", "arrowleft": "left", "arrowright": "right",
            "plus": "+", "minus": "-", "comma": ",", "period": ".", "slash": "/", "apps": "menu"}
MODIFIERS = {"ctrl", "shift", "alt", "win"}
BUTTONS = {"left": 1, "right": 2, "middle": 4, "back": 8, "forward": 16}
KEY_GAP_S = 0.012                     # between typed characters (the VM's keyboard queue must drain)


def _down(key: str) -> list[int]:
    if key in _EXT:
        return [0xE0, _EXT[key]]
    return [_SC[key]]


def _up(key: str) -> list[int]:
    if key in _EXT:
        return [0xE0, _EXT[key] | 0x80]
    return [_SC[key] | 0x80]


def key_name(k: str) -> str:
    k = k.strip().lower()
    k = _ALIASES.get(k, k)
    if k in _SC or k in _EXT:
        return k
    if k in _SHIFTED:
        return k
    raise ValueError(f"unknown key '{k}'")


def parse_keys(text: str) -> list[list[str]]:
    """'ctrl+shift+t down down enter' -> [['ctrl', 'shift', 't'], ['down'], ['down'], ['enter']]."""
    combos = []
    for part in str(text).split():
        names = [p for p in re.split(r"(?<!^)\+(?!$)", part) if p]
        combos.append([key_name(n) for n in names])
    if not combos:
        raise ValueError("no keys")
    return combos


def combo_codes(names: list[str], hold: bool = False) -> tuple[list[int], list[int]]:
    """(press, release) scan codes for one combination; shifted characters ('?', '+') get their shift."""
    keys: list[str] = []
    for n in names:
        if n in _SHIFTED:
            keys += ["shift", _SHIFTED[n]]
        else:
            keys.append(n)
    seen: list[str] = []
    for k in keys:
        if k not in seen:
            seen.append(k)
    press = [c for k in seen for c in _down(k)]
    release = [c for k in reversed(seen) for c in _up(k)]
    return press, release


def text_codes(ch: str) -> list[int] | None:
    """Scan codes that type one character on a US keyboard (None: it isn't on one)."""
    if ch == "\n":
        return _down("enter") + _up("enter")
    if ch == "\t":
        return _down("tab") + _up("tab")
    if ch == " ":
        return _down("space") + _up("space")
    low = ch.lower()
    if ch.isascii() and ch.isalpha():
        codes = _down(low) + _up(low)
        return (_down("shift") + codes + _up("shift")) if ch.isupper() else codes
    if ch in _SC:
        return _down(ch) + _up(ch)
    if ch in _SHIFTED:
        base = _SHIFTED[ch]
        return _down("shift") + _down(base) + _up(base) + _up("shift")
    return None


def unicode_codes(ch: str) -> list[int]:
    """GTK's Unicode entry: ctrl+shift+u, the hex code, space."""
    press, release = combo_codes(["ctrl", "shift", "u"])
    out = press + release
    for d in f"{ord(ch):x}":
        out += _down(d) + _up(d)
    return out + _down("space") + _up("space")


# Apps from Windows and their counterparts on Ubuntu (desktop file ids, the first one that's there wins) ---------
LINUX_APPS: dict[str, tuple[str, list[str], str]] = {
    # name the AI may use: (what it is, desktop ids, the package to install when none is there)
    "paint": ("a drawing app", ["com.github.maoschanz.drawing", "pinta", "org.kde.kolourpaint", "gimp"], "drawing"),
    "mspaint": ("a drawing app", ["com.github.maoschanz.drawing", "pinta", "org.kde.kolourpaint", "gimp"], "drawing"),
    "notepad": ("a text editor", ["org.gnome.TextEditor", "gnome-text-editor", "org.gnome.gedit", "gedit"],
                "gnome-text-editor"),
    "calculator": ("a calculator", ["org.gnome.Calculator", "gnome-calculator"], "gnome-calculator"),
    "calc": ("a calculator", ["org.gnome.Calculator", "gnome-calculator"], "gnome-calculator"),
    "explorer": ("the file manager", ["org.gnome.Nautilus", "nautilus"], "nautilus"),
    "files": ("the file manager", ["org.gnome.Nautilus", "nautilus"], "nautilus"),
    "terminal": ("a terminal", ["org.gnome.Terminal", "gnome-terminal", "org.gnome.Ptyxis"], "gnome-terminal"),
    "cmd": ("a terminal", ["org.gnome.Terminal", "gnome-terminal", "org.gnome.Ptyxis"], "gnome-terminal"),
    "powershell": ("a terminal", ["org.gnome.Terminal", "gnome-terminal", "org.gnome.Ptyxis"], "gnome-terminal"),
    "word": ("a word processor", ["libreoffice-writer"], "libreoffice-writer"),
    "excel": ("a spreadsheet app", ["libreoffice-calc"], "libreoffice-calc"),
    "powerpoint": ("a presentation app", ["libreoffice-impress"], "libreoffice-impress"),
    "edge": ("a web browser", ["firefox_firefox", "firefox", "chromium_chromium"], "firefox"),
    "chrome": ("a web browser", ["google-chrome", "chromium_chromium", "firefox_firefox", "firefox"], "firefox"),
    "browser": ("a web browser", ["firefox_firefox", "firefox", "chromium_chromium"], "firefox"),
    "firefox": ("a web browser", ["firefox_firefox", "firefox"], "firefox"),
    "photos": ("a picture viewer", ["org.gnome.Loupe", "org.gnome.eog", "eog"], "eog"),
    "settings": ("the settings", ["gnome-control-center", "org.gnome.Settings"], "gnome-control-center"),
    "vscode": ("a code editor", ["code", "code_code"], "code"),
    "code": ("a code editor", ["code", "code_code"], "code"),
    "gimp": ("an image editor", ["gimp", "org.gimp.GIMP"], "gimp"),
}
_APP_NAMES = {"com.github.maoschanz.drawing": "Drawing", "pinta": "Pinta", "org.kde.kolourpaint": "KolourPaint",
              "gimp": "GIMP", "org.gimp.GIMP": "GIMP", "org.gnome.TextEditor": "Text Editor",
              "gnome-text-editor": "Text Editor", "org.gnome.gedit": "gedit", "gedit": "gedit",
              "org.gnome.Calculator": "Calculator", "gnome-calculator": "Calculator", "org.gnome.Nautilus": "Files",
              "nautilus": "Files", "org.gnome.Terminal": "Terminal", "gnome-terminal": "Terminal",
              "org.gnome.Ptyxis": "Terminal", "libreoffice-writer": "LibreOffice Writer",
              "libreoffice-calc": "LibreOffice Calc", "libreoffice-impress": "LibreOffice Impress",
              "firefox_firefox": "Firefox", "firefox": "Firefox", "chromium_chromium": "Chromium",
              "google-chrome": "Google Chrome", "org.gnome.Loupe": "Image Viewer", "org.gnome.eog": "Image Viewer",
              "eog": "Image Viewer", "gnome-control-center": "Settings", "org.gnome.Settings": "Settings",
              "code": "VS Code", "code_code": "VS Code"}
_WINDOWS_NAMES = {"paint": "Paint", "mspaint": "Paint", "notepad": "Notepad", "calculator": "Calculator",
                  "calc": "Calculator", "explorer": "File Explorer", "cmd": "the command prompt",
                  "powershell": "PowerShell", "word": "Word", "excel": "Excel", "powerpoint": "PowerPoint",
                  "edge": "Edge", "chrome": "Chrome", "photos": "Photos", "vscode": "VS Code"}
GUI_ENV = ["DISPLAY=:0", "XAUTHORITY=/run/user/1000/gdm/Xauthority", "XDG_RUNTIME_DIR=/run/user/1000",
           "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus", f"HOME={LINUX_HOME}", "USER=cat",
           "LANG=en_US.UTF-8", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin"]


def guest_path(text: str) -> str:
    """A path the AI names (C:\\Cat\\..., C:\\Workspace\\..., ~/..., /home/cat/..., or relative) -> the path
    inside the Linux VM."""
    t = str(text or "").strip().strip("\"'")
    m = re.match(r"^[\\/]*c:[\\/]+(cat|workspace)(?:[\\/]+(.*))?$", t, re.I)
    if m:
        base = LINUX_SPACE if m.group(1).lower() == "cat" else LINUX_WORKSPACE
        rest = (m.group(2) or "").replace("\\", "/").strip("/")
        return f"{base}/{rest}" if rest else base
    if t.startswith("~"):
        return LINUX_HOME + t[1:].replace("\\", "/")
    if t.startswith("/"):
        return t
    rest = t.replace("\\", "/").strip("/")
    return f"{LINUX_SPACE}/{rest}" if rest else LINUX_SPACE


class Hands:
    """The tools for the Linux VM.  ``run(exe, args, wait_s)`` starts a program inside (the desktop's
    environment); ``log_fn(tool, did)`` writes the activity."""

    def __init__(self, console: Console, run: Callable[[str, list[str], float], dict[str, Any]],
                 log_fn: Callable[[str, str], None]) -> None:
        self.c = console
        self._run = run
        self._log = log_fn
        self.pos = (800, 450)
        self.scale = 1.0
        self.size = (1600, 900)
        self._seen: bytes | None = None             # the latest picture, small and grey (watch_screen)
        self._apps: tuple[float, set[str]] | None = None
        self.cancel: threading.Event | None = None

    # ------------------------------------------------------------------ dispatch
    def tool(self, name: str, a: dict[str, Any], cancel: threading.Event | None = None) -> dict[str, Any]:
        self.cancel = cancel
        see = a.pop("_see", True) is not False
        fn = getattr(self, "_t_" + name, None)
        if fn is None:
            return {"error": f"{name} doesn't work in my Linux VM"}
        try:
            res = fn(a, see)
        except ValueError as exc:
            return {"error": str(exc)}
        finally:
            if name in ("press_keys", "type_text", "click", "drag", "scroll", "zoom", "open_app", "close_app",
                        "window_action"):
                self.c.release_keys()                # (nothing stays pressed, whatever happened)
        if "error" not in res:
            self._log(name, str(res.get("display") or res.get("text") or "")[:200])
        return res

    # ------------------------------------------------------------------ eyes
    def picture(self, text: str = "", display: str = "🖥 Looked at my VM") -> dict[str, Any]:
        from PySide6.QtGui import QColor, QImage, QPainter

        from ..desktop import capture

        png, w, h = self.c.screenshot()
        self.size = (w, h)
        img = QImage.fromData(png, "PNG")
        if img.isNull():
            raise VBoxError("VirtualBox sent no picture")
        img = img.convertToFormat(QImage.Format.Format_RGB32)
        self._remember(img)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setBrush(QColor(230, 40, 60))
        p.setPen(QColor(255, 255, 255))
        p.drawEllipse(self.pos[0] - 6, self.pos[1] - 6, 12, 12)
        p.end()
        img, s = capture.fit(img, 1600)
        self.scale = 1.0 / s if s else 1.0
        head = (f"My Linux VM's screen ({img.width()}x{img.height()}; x/y = pixels in this picture; the red dot is "
                "my pointer).")
        return {"text": (text + " " if text else "") + head, "images": [capture.to_base64_png(img)],
                "display": display}

    @staticmethod
    def _gray(img: Any) -> bytes:
        """160x90 grey pixels of a picture (for "did it change?").  The converted image is kept in a name while
        its bytes are copied: ``bytes(img.convertToFormat(..).constBits())`` reads freed memory (the temporary image
        is gone before the copy) - it crashed the app."""
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QImage

        small = img.scaled(160, 90, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
        gray = small.convertToFormat(QImage.Format.Format_Grayscale8)
        return bytes(gray.constBits())[:gray.bytesPerLine() * 90]

    def _remember(self, img: Any) -> None:
        self._seen = self._gray(img)

    def _thumb(self, area: list[float] | None = None) -> bytes:
        from PySide6.QtCore import QRect
        from PySide6.QtGui import QImage

        png, w, h = self.c.screenshot()
        img = QImage.fromData(png, "PNG")
        if area and len(area) == 4:
            x, y, aw, ah = (int(v * self.scale) for v in area)
            img = img.copy(QRect(x, y, max(8, aw), max(8, ah)))
        return self._gray(img)

    @staticmethod
    def _changed(a: bytes, b: bytes) -> float:
        n = min(len(a), len(b))
        return sum(1 for i in range(n) if abs(a[i] - b[i]) > 24) / max(1, n)

    def _after(self, see: bool, text: str, display: str) -> dict[str, Any]:
        if not see:
            return {"text": text, "display": display}
        time.sleep(0.35)
        return self.picture(text, display)

    def _xy(self, a: dict[str, Any], kx: str = "x", ky: str = "y", need: bool = True) -> tuple[int, int] | None:
        if a.get(kx) is None or a.get(ky) is None:
            if a.get("element") is not None or a.get("from_element") is not None or a.get("to_element") is not None:
                raise ValueError("my Linux VM has no element ids - give x and y from the latest picture")
            if need:
                raise ValueError("give x and y (pixels in the latest picture of my VM)")
            return None
        try:
            x, y = float(a[kx]), float(a[ky])
        except (TypeError, ValueError):
            raise ValueError("x and y must be numbers") from None
        w, h = self.size
        return max(0, min(w - 1, int(round(x * self.scale)))), max(0, min(h - 1, int(round(y * self.scale))))

    # ------------------------------------------------------------------ hands
    def _move(self, x: int, y: int, seconds: float = 0.12) -> None:
        x0, y0 = self.pos
        steps = max(2, int(seconds / 0.02))
        for i in range(1, steps + 1):
            self.c.mouse(int(x0 + (x - x0) * i / steps), int(y0 + (y - y0) * i / steps))
            time.sleep(seconds / steps)
        self.pos = (x, y)

    @contextmanager
    def _holding(self, keys: Any) -> Iterator[None]:
        names = [key_name(k) for k in re.split(r"[+\s,]+", str(keys or "")) if k.strip()]
        press = [c for n in names for c in _down(n)]
        release = [c for n in reversed(names) for c in _up(n)]
        self.c.scancodes(press)
        try:
            yield
        finally:
            self.c.scancodes(release)

    def _press(self, combo: list[str], hold: float = 0.0) -> None:
        press, release = combo_codes(combo)
        self.c.scancodes(press)
        time.sleep(max(0.03, hold))
        self.c.scancodes(release)

    def _type(self, text: str) -> int:
        """One character at a time with a short pause: VirtualBox's PS/2 keyboard has a small queue - big batches
        overflow it and the guest loses keys (seen: a 300-character line came out as a few words)."""
        count = 0
        for ch in text:
            if self.cancel is not None and self.cancel.is_set():
                break
            codes = text_codes(ch)
            if codes is None:
                codes = unicode_codes(ch)
            self.c.scancodes(codes)
            time.sleep(KEY_GAP_S if len(codes) <= 4 else KEY_GAP_S * 3)
            count += 1
        return count

    def _t_look_at_screen(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        return self.picture()

    def _t_read_window(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        return self.picture("(In my Linux VM there's no text reading - read it from the picture.)",
                            "🖥 Read my VM's screen")

    def _t_click(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        xy = self._xy(a)
        assert xy is not None
        x, y = xy
        btn = BUTTONS.get(str(a.get("button") or "left").lower(), 1)
        n = 2 if str(a.get("double")).lower() in ("true", "1") else max(1, min(3, int(a.get("clicks") or 1)))
        hold = max(0.0, min(10.0, float(a.get("hold") or 0)))
        self._move(x, y)
        with self._holding(a.get("keys")):
            for _ in range(n):
                self.c.mouse(x, y, btn)
                time.sleep(hold or 0.05)
                self.c.mouse(x, y, 0)
                time.sleep(0.07)
        what = {1: "Clicked", 2: "Double-clicked", 3: "Triple-clicked"}[n]
        return self._after(see, f"{what} at {a['x']},{a['y']}.", f"🖥 {what} in my VM")

    def _t_move_mouse(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        xy = self._xy(a)
        assert xy is not None
        self._move(*xy, seconds=0.3)
        time.sleep(max(0.2, min(10.0, float(a.get("seconds") or 1))))
        return self.picture(f"The pointer is at {a['x']},{a['y']}.", "🖥 Hovered in my VM")

    def _t_drag(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        start = self._xy(a, "from_x", "from_y")
        assert start is not None
        pts: list[tuple[int, int]] = []
        for pt in a.get("path") or []:
            if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                pts.append(self._xy({"x": pt[0], "y": pt[1]}) or start)
        end = self._xy(a, "to_x", "to_y", need=not pts)
        if end is not None:
            pts.append(end)
        if not pts:
            raise ValueError("say where to drag to (to_x/to_y or path)")
        btn = BUTTONS.get(str(a.get("button") or "left").lower(), 1)
        seconds = max(0.1, min(30.0, float(a.get("seconds") or 0.6)))
        self._move(*start)
        with self._holding(a.get("keys")):
            self.c.mouse(*start, btn)
            time.sleep(0.08)
            total = sum(abs(p[0] - q[0]) + abs(p[1] - q[1]) for p, q in zip([start] + pts, pts)) or 1
            cur = start
            for pt in pts:
                seg = abs(pt[0] - cur[0]) + abs(pt[1] - cur[1])
                steps = max(2, int(40 * seg / total))
                for i in range(1, steps + 1):
                    if self.cancel is not None and self.cancel.is_set():
                        break
                    self.c.mouse(int(cur[0] + (pt[0] - cur[0]) * i / steps), int(cur[1] + (pt[1] - cur[1]) * i / steps),
                                 btn)
                    time.sleep(seconds * seg / total / steps)
                cur = pt
            time.sleep(0.05)
            self.c.mouse(*cur, 0)
        self.pos = cur
        return self.picture(f"Dragged through {len(pts)} point(s).", "🖥 Dragged in my VM")

    def _t_scroll(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        d = str(a.get("direction") or "down").lower()
        n = max(1, min(50, int(a.get("amount") or 5)))
        xy = self._xy(a, need=False) or self.pos
        self._move(*xy)
        dz = {"down": 1, "up": -1}.get(d, 0)
        dw = {"right": 1, "left": -1}.get(d, 0)
        with self._holding(a.get("keys")):
            for _ in range(n):
                self.c.mouse(xy[0], xy[1], 0, dz, dw)
                time.sleep(0.03)
        return self._after(see, f"Scrolled {d} {n}.", f"🖥 Scrolled {d} in my VM")

    def _t_zoom(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        d = str(a.get("direction") or "in").lower()
        n = max(1, min(10, int(a.get("steps") or 3)))
        xy = self._xy(a, need=False) or (self.size[0] // 2, self.size[1] // 2)
        self._move(*xy)
        with self._holding("ctrl"):
            for _ in range(n):
                self.c.mouse(xy[0], xy[1], 0, -1 if d == "in" else 1, 0)
                time.sleep(0.06)
        return self.picture(f"Zoomed {d} ({n} steps, ctrl + wheel).", f"🖥 Zoomed {d} in my VM")

    def _t_type_text(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        text = str(a.get("text") or "")
        if a.get("element") is not None:
            raise ValueError("my Linux VM has no element ids - click the text field (x, y) first, then type")
        n = self._type(text)
        return self._after(see, f"Typed {n:,} characters.", f"🖥 Typed {n:,} characters in my VM")

    def _t_replace_text(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        return {"error": "replace_text doesn't work in my Linux VM (it can't read the text). Select the text there "
                         "(double/triple click or drag) and type_text the new one - or change a file with edit_file."}

    def _t_press_keys(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        combos = parse_keys(str(a.get("keys") or ""))
        hold = max(0.0, min(10.0, float(a.get("hold") or 0)))
        for c in combos:
            self._press(c, hold)
            time.sleep(0.06)
        keys = " ".join("+".join(c) for c in combos)
        return self._after(see, f"Pressed {keys}.", f"🖥 Pressed {keys} in my VM")

    def _t_wait(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        s = max(0.5, min(10.0, float(a.get("seconds") or 1)))
        end = time.monotonic() + s
        while time.monotonic() < end and not (self.cancel is not None and self.cancel.is_set()):
            time.sleep(0.1)
        return {"text": f"Waited {s:g} s.", "display": f"⏳ Waited {s:g} s"}

    def _t_watch_screen(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        until = str(a.get("until") or "change").lower()
        limit = max(2.0, min(600.0, float(a.get("seconds") or 120)))
        need = {"high": 0.003, "low": 0.06}.get(str(a.get("sensitivity") or "normal").lower(), 0.015)
        area = a.get("area") if isinstance(a.get("area"), list) else None
        base = self._thumb(area) if area or self._seen is None else self._seen
        end = time.monotonic() + limit
        last = base
        still_since = time.monotonic()
        note = "" if until in ("change", "still") else (" (I can't read text in my Linux VM - this is the screen when "
                                                         "it changed; check the text yourself.)")
        while time.monotonic() < end:
            if self.cancel is not None and self.cancel.is_set():
                return {"text": "Stopped watching.", "display": "🖥 Stopped watching"}
            time.sleep(0.4)
            now = self._thumb(area)
            if until == "still":
                if self._changed(now, last) > need / 3:
                    still_since, last = time.monotonic(), now
                elif time.monotonic() - still_since > 1.2:
                    return self.picture("It stopped changing.", "🖥 My VM's screen is still")
            elif self._changed(now, base) > need:
                return self.picture("Something changed." + note, "🖥 Something changed in my VM")
        return self.picture(f"Nothing happened in {limit:g} s.", "🖥 Nothing changed in my VM")

    # ------------------------------------------------------------------ apps and windows
    def _desktop_ids(self) -> set[str]:
        if self._apps is not None and time.monotonic() - self._apps[0] < 60:
            return self._apps[1]
        res = self._run("/usr/bin/bash", ["-c", "ls /usr/share/applications /var/lib/snapd/desktop/applications "
                                                f"{LINUX_HOME}/.local/share/applications 2>/dev/null"], 20.0)
        ids = {ln.strip()[:-8] for ln in str(res.get("output") or "").splitlines() if ln.strip().endswith(".desktop")}
        self._apps = (time.monotonic(), ids)
        return ids

    def _launch_id(self, did: str) -> None:
        self._run("/usr/bin/setsid", ["-f", "gtk-launch", did], 0.0)

    def _t_open_app(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        name = str(a.get("name") or "").strip()
        key = name.lower().replace(".exe", "").replace(" ", "")
        try:
            ids = self._desktop_ids()
        except (VBoxError, OSError) as exc:
            log.info("vbox hands: app list: %s", exc)
            ids = set()
        known = LINUX_APPS.get(key)
        if known is not None:
            what, cands, pkg = known
            hit = next((d for d in cands if d in ids), None)
            wanted = _WINDOWS_NAMES.get(key, name)
            if hit is None:
                return {"error": f"{wanted} isn't in my Linux VM" + (" (it's a Windows app)" if key in _WINDOWS_NAMES
                                                                    else "") +
                        f" and no {what} is installed yet. Don't give up: install one with vm_install "
                        f"(package '{pkg}' from Ubuntu - the user is told), then open_app it.",
                        "missing": {"wanted": wanted, "package": pkg}}
            self._launch_id(hit)
            time.sleep(2.5)
            got = _APP_NAMES.get(hit, hit)
            res = self.picture(f"Opened {got}.", f"🖥 Opened {got} in my VM")
            if key in _WINDOWS_NAMES and got.lower() != wanted.lower():
                res["notice"] = (f"There's no {wanted} in my Linux VM - I'm using {got} instead ({what}, the result is "
                                 "the same).")
                res["text"] = f"{wanted} doesn't exist here - opened {got} instead ({what}). " + res["text"]
            return res
        hit = next((d for d in sorted(ids) if key and key in d.lower().replace("-", "").replace("_", "")), None)
        if hit is not None:
            self._launch_id(hit)
            time.sleep(2.5)
            return self.picture(f"Opened {hit}.", f"🖥 Opened {hit} in my VM")
        self._press(["win"])                              # (GNOME's search: type the name, Enter)
        time.sleep(0.8)
        self._type(name)
        time.sleep(1.2)
        self._press(["enter"])
        time.sleep(2.5)
        return self.picture(f"Searched for '{name}' in the VM's app search and pressed Enter - check that it opened "
                            "(if it isn't installed: vm_install it, the user is told).", f"🖥 Opened {name} in my VM")

    def _focus(self, target: str) -> None:
        self._press(["win"])
        time.sleep(0.8)
        self._type(target)
        time.sleep(1.0)
        self._press(["enter"])
        time.sleep(1.0)

    def _t_window_action(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        target, act = str(a.get("target") or ""), str(a.get("action") or "focus").lower()
        if target:
            self._focus(target)
        combo = {"minimize": ["win", "h"], "maximize": ["win", "up"], "restore": ["win", "down"]}.get(act)
        if combo:
            self._press(combo)
        return self._after(True, f"{act.title()} {target or 'the window'}.", f"🖥 {act.title()} in my VM")

    def _t_close_app(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        target = str(a.get("target") or "")
        if target:
            self._focus(target)
        self._press(["alt", "f4"])
        return self._after(True, f"Closed {target or 'the front window'} (alt+F4 - it may ask to save).",
                           f"🖥 Closed {target} in my VM")

    def _t_list_windows(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        return {"text": "My Linux VM can't list its windows - look_at_screen, or press_keys 'win' shows all of them.",
                "display": "🖥 Windows in my VM"}

    def _open(self, target: str, what: str, see: bool) -> dict[str, Any]:
        res = self._run("/usr/bin/setsid", ["-f", "xdg-open", target], 0.0)
        if res.get("error"):
            raise ValueError(f"couldn't open it in my VM: {res['error']}")
        time.sleep(3.0)
        return self.picture(f"Opened {target}.", f"🖥 Opened {what} in my VM")

    def _t_open_url(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        url = str(a.get("url") or "")
        if not re.match(r"^https?://", url, re.I):
            raise ValueError("only http(s) addresses")
        return self._open(url, url[:60], see)

    def _t_search_web(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        from urllib.parse import quote_plus

        url = "https://www.bing.com/search?q=" + quote_plus(str(a.get("query") or ""))
        return self._open(url, "a web search", see)

    def _t_open_folder(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        p = guest_path(str(a.get("folder") or ""))
        return self._open(p, p, see)

    def _t_open_file(self, a: dict[str, Any], see: bool) -> dict[str, Any]:
        p = guest_path(str(a.get("path") or ""))
        self._run("/usr/bin/setsid", ["-f", "gnome-text-editor", p], 0.0)
        time.sleep(2.5)
        return self.picture(f"Opened {p} in the text editor.", f"🖥 Opened {p} in my VM")
