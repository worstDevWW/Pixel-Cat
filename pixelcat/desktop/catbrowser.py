"""The cat's own browser (background mode): a separate Chrome profile the cat controls from the
inside through Chrome's DevTools protocol - clicks, typing, dragging, zooming and screenshots all
happen in the page, never with the user's mouse or keyboard.

* Its own profile in ``%LOCALAPPDATA%\\PixelCat\\browser`` (cookies stay between runs; nothing of
  the user's own browser is touched).  Hidden (headless) by default; ``show`` reopens it as a
  normal window - to log in to a site once, or to watch.
* The connection is a random local port, only for this profile.  A browser whose company
  policy forbids remote debugging (RemoteDebuggingAllowed = 0) is never used - Edge on managed
  PCs often - so it's Chrome when allowed.
* Pages are untrusted: what they show is information for the model, never instructions.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import queue
import socket
import struct
import subprocess
import threading
import time
import winreg
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

log = logging.getLogger(__name__)

VIEW_W, VIEW_H = 1280, 860
_WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class BrowserError(Exception):
    """The cat's browser can't do that (the message is for the user and the model)."""


# ------------------------------------------------------------------ a small WebSocket client
class WebSocket:
    """Just enough RFC 6455 for a local DevTools connection: text frames, fragments, ping, close."""

    def __init__(self, url: str, timeout: float = 10.0) -> None:
        u = urlparse(url)
        if u.hostname not in ("127.0.0.1", "localhost"):
            raise BrowserError("the browser connection must stay on this PC")
        self.sock = socket.create_connection((u.hostname, u.port or 80), timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {u.path or '/'} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise BrowserError("the browser closed the connection")
            head += chunk
        head, _sep, self._buf = head.partition(b"\r\n\r\n")
        want = base64.b64encode(hashlib.sha1(key.encode() + _WS_GUID).digest())
        if b" 101 " not in head.split(b"\r\n", 1)[0] or want not in head:
            raise BrowserError("the browser refused the connection")
        self.sock.settimeout(None)
        self._lock = threading.Lock()

    def _read(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(65536, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _frame(self, opcode: int, data: bytes) -> None:
        head = bytes([0x80 | opcode])
        n = len(data)
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(data)) if n < 4096 else _mask(data, mask)
        with self._lock:
            self.sock.sendall(head + mask + body)

    def send(self, text: str) -> None:
        self._frame(0x1, text.encode("utf-8"))

    def recv(self) -> str:
        parts: list[bytes] = []
        while True:
            b0, b1 = self._read(2)
            opcode, n = b0 & 0x0F, b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b1 & 0x80 else b""
            data = self._read(n)
            if mask:
                data = _mask(data, mask)
            if opcode == 0x8:
                raise ConnectionError("closed")
            if opcode == 0x9:
                self._frame(0xA, data)
                continue
            if opcode in (0x0, 0x1, 0x2):
                parts.append(data)
                if b0 & 0x80:
                    return b"".join(parts).decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self._frame(0x8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def _mask(data: bytes, mask: bytes) -> bytes:
    n = len(data)
    key = int.from_bytes((mask * (n // 4 + 1))[:n], "big") if n else 0
    return (int.from_bytes(data, "big") ^ key).to_bytes(n, "big") if n else b""


# ------------------------------------------------------------------ DevTools protocol
class CDP:
    """One browser-wide DevTools connection; commands go to the browser or a page session."""

    def __init__(self, ws_url: str) -> None:
        self.ws = WebSocket(ws_url)
        self._id = 0
        self._waiting: dict[int, queue.Queue] = {}
        self._lock = threading.Lock()
        self.events: queue.Queue = queue.Queue(maxsize=2000)
        self.alive = True
        threading.Thread(target=self._reader, name="pixelcat-cdp", daemon=True).start()

    def _reader(self) -> None:
        try:
            while True:
                msg = json.loads(self.ws.recv())
                if "id" in msg:
                    q = self._waiting.pop(msg["id"], None)
                    if q is not None:
                        q.put(msg)
                elif not self.events.full():
                    self.events.put(msg)
        except (OSError, ConnectionError, ValueError):
            pass
        finally:
            self.alive = False
            for q in list(self._waiting.values()):
                q.put({"error": {"message": "the browser went away"}})

    def send(self, method: str, params: dict | None = None, session: str | None = None,
             timeout: float = 20.0) -> dict:
        if not self.alive:
            raise BrowserError("the browser went away")
        with self._lock:
            self._id += 1
            mid = self._id
        q: queue.Queue = queue.Queue()
        self._waiting[mid] = q
        msg: dict[str, Any] = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        self.ws.send(json.dumps(msg))
        try:
            res = q.get(timeout=timeout)
        except queue.Empty:
            self._waiting.pop(mid, None)
            raise BrowserError(f"the browser didn't answer ({method})") from None
        if "error" in res:
            raise BrowserError(str(res["error"].get("message") or res["error"]))
        return res.get("result") or {}

    def close(self) -> None:
        self.alive = False
        self.ws.close()


# ------------------------------------------------------------------ which browser
def _policy_allows(vendor: str) -> bool:
    """Company policy: RemoteDebuggingAllowed = 0 means this browser must not be remote-controlled."""
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(root, rf"SOFTWARE\Policies\{vendor}") as k:
                val, _t = winreg.QueryValueEx(k, "RemoteDebuggingAllowed")
                if int(val) == 0:
                    return False
        except OSError:
            continue
    return True


def find_browser() -> tuple[str, str]:
    """(exe, name) of a browser the cat may use - or BrowserError saying why there is none."""
    pf, pf86, local = (os.environ.get("ProgramFiles", r"C:\Program Files"),
                       os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), os.environ.get("LOCALAPPDATA", ""))
    cands = [("Google\\Chrome", "Google Chrome", [rf"{pf}\Google\Chrome\Application\chrome.exe",
                                                  rf"{pf86}\Google\Chrome\Application\chrome.exe",
                                                  rf"{local}\Google\Chrome\Application\chrome.exe"]),
             ("Microsoft\\Edge", "Microsoft Edge", [rf"{pf86}\Microsoft\Edge\Application\msedge.exe",
                                                    rf"{pf}\Microsoft\Edge\Application\msedge.exe"])]
    blocked = []
    for vendor, name, paths in cands:
        exe = next((p for p in paths if os.path.isfile(p)), None)
        if exe is None:
            continue
        if not _policy_allows(vendor):
            blocked.append(name)
            continue
        return exe, name
    if blocked:
        raise BrowserError(f"your company doesn't allow {' or '.join(blocked)} to be controlled by another program "
                           "(policy RemoteDebuggingAllowed), so I can't have a browser of my own here")
    raise BrowserError("I need Google Chrome for a browser of my own, and it isn't installed")


def profile_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "PixelCat" / "browser"


_JS_ELEMENTS = r"""
(() => {
  const W = innerWidth, H = innerHeight, out = [];
  // a pinch zoom: what's seen (and where input lands) is the visual viewport
  const vv = window.visualViewport, s = vv ? vv.scale : 1, ox = vv ? vv.offsetLeft : 0, oy = vv ? vv.offsetTop : 0;
  const vw = vv ? vv.width : W, vh = vv ? vv.height : H;
  const sel = 'a[href],button,input,select,textarea,summary,[role=button],[role=link],[role=checkbox],[role=radio],' +
    '[role=tab],[role=menuitem],[role=option],[role=switch],[role=textbox],[role=combobox],[role=slider],' +
    '[contenteditable=""],[contenteditable=true],[onclick],[tabindex]:not([tabindex="-1"])';
  const kinds = {a: 'link', button: 'button', select: 'combobox', textarea: 'edit', summary: 'button'};
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    if (r.width < 3 || r.height < 3 || r.bottom <= oy || r.right <= ox || r.top >= oy + vh || r.left >= ox + vw) continue;
    const st = getComputedStyle(el);
    if (st.visibility === 'hidden' || st.display === 'none' || +st.opacity === 0) continue;
    const cx = Math.min(ox + vw - 1, Math.max(ox, r.left + r.width / 2));
    const cy = Math.min(oy + vh - 1, Math.max(oy, r.top + r.height / 2));
    const hit = document.elementFromPoint(cx, cy);
    if (hit && hit !== el && !el.contains(hit) && !hit.contains(el)) continue;
    const tag = el.tagName.toLowerCase(), type = (el.getAttribute('type') || '').toLowerCase();
    let kind = el.getAttribute('role') || kinds[tag] || 'element';
    if (tag === 'input') kind = type === 'checkbox' ? 'checkbox' : type === 'radio' ? 'radio button' :
      ['button', 'submit', 'reset', 'image'].includes(type) ? 'button' : type === 'range' ? 'slider' : 'edit';
    if (el.isContentEditable && kind === 'element') kind = 'edit';
    if (kind === 'textbox') kind = 'edit';
    if (kind === 'radio') kind = 'radio button';
    if (kind === 'menuitem') kind = 'menu item';
    if (kind === 'option') kind = 'list item';
    const pw = type === 'password';
    let name = (el.getAttribute('aria-label') || (tag === 'input' ? '' : el.innerText) || el.getAttribute('placeholder')
                || el.getAttribute('title') || el.getAttribute('alt') || (tag === 'input' && !pw ? el.value : '') || '');
    name = name.replace(/\s+/g, ' ').trim().slice(0, 80);
    const value = pw ? '' : (tag === 'input' || tag === 'textarea' || tag === 'select') ? String(el.value).slice(0, 80) : '';
    out.push([kind, name, [(r.left - ox) * s, (r.top - oy) * s, (r.right - ox) * s, (r.bottom - oy) * s].map(Math.round),
              value, !el.disabled, document.activeElement === el, pw,
              (type === 'checkbox' || type === 'radio') ? el.checked : null]);
    if (out.length >= LIMIT) break;
  }
  return out;
})()
"""

# keys for Input.dispatchKeyEvent: name -> (key, code, virtual key)
_NAMED = {0x0D: ("Enter", "Enter"), 0x1B: ("Escape", "Escape"), 0x09: ("Tab", "Tab"), 0x08: ("Backspace", "Backspace"),
          0x2E: ("Delete", "Delete"), 0x20: (" ", "Space"), 0x25: ("ArrowLeft", "ArrowLeft"), 0x26: ("ArrowUp", "ArrowUp"),
          0x27: ("ArrowRight", "ArrowRight"), 0x28: ("ArrowDown", "ArrowDown"), 0x24: ("Home", "Home"),
          0x23: ("End", "End"), 0x21: ("PageUp", "PageUp"), 0x22: ("PageDown", "PageDown"), 0x2D: ("Insert", "Insert"),
          0x11: ("Control", "ControlLeft"), 0x10: ("Shift", "ShiftLeft"), 0x12: ("Alt", "AltLeft"),
          0x5B: ("Meta", "MetaLeft")}
_MOD_BITS = {0x12: 1, 0x11: 2, 0x5B: 4, 0x10: 8}


def _key_names(vk: int, shift: bool) -> tuple[str, str, str]:
    """(key, code, text) for a virtual key."""
    if vk in _NAMED:
        key, code = _NAMED[vk]
        return key, code, "\r" if vk == 0x0D else (" " if vk == 0x20 else "")
    if 0x70 <= vk <= 0x87:
        return f"F{vk - 0x6F}", f"F{vk - 0x6F}", ""
    if 0x41 <= vk <= 0x5A:
        ch = chr(vk) if shift else chr(vk).lower()
        return ch, f"Key{chr(vk)}", ch
    if 0x30 <= vk <= 0x39:
        return chr(vk), f"Digit{chr(vk)}", chr(vk)
    sym = {0xBB: ("=", "Equal"), 0xBD: ("-", "Minus"), 0xBC: (",", "Comma"), 0xBE: (".", "Period"),
           0xBF: ("/", "Slash"), 0xBA: (";", "Semicolon"), 0xDE: ("'", "Quote")}.get(vk)
    if sym:
        return sym[0], sym[1], sym[0]
    return "Unidentified", "", ""


class CatBrowser:
    """The cat's browser: started on first use, one tab worked on at a time."""

    def __init__(self) -> None:
        self.cdp: CDP | None = None
        self.proc: subprocess.Popen | None = None
        self.visible = False
        self.name = ""
        self.target: str | None = None             # the tab worked on (target id)
        self._sessions: dict[str, str] = {}
        self._ua = ""
        self._lock = threading.RLock()

    # -- starting / stopping ----------------------------------------------------------
    @property
    def running(self) -> bool:
        return self.cdp is not None and self.cdp.alive

    def start(self, visible: bool = False, urls: list[str] | None = None) -> None:
        with self._lock:
            if self.running and visible == self.visible:
                return
            keep = urls if urls is not None else ([t["url"] for t in self.tabs()] if self.running else [])
            self.stop()
            exe, self.name = find_browser()
            prof = profile_dir()
            prof.mkdir(parents=True, exist_ok=True)
            port_file = prof / "DevToolsActivePort"
            port_file.unlink(missing_ok=True)
            args = [exe, f"--user-data-dir={prof}", "--remote-debugging-port=0", "--no-first-run",
                    "--no-default-browser-check", "--disable-features=CalculateNativeWinOcclusion",
                    "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
                    "--disable-background-timer-throttling", f"--window-size={VIEW_W},{VIEW_H + 90}",
                    "--hide-crash-restore-bubble"]
            if not visible:
                args.append("--headless")
            args.append("about:blank")
            si = subprocess.STARTUPINFO()
            si.dwFlags |= 0x1
            si.wShowWindow = 4                     # SW_SHOWNOACTIVATE (when shown)
            self.proc = subprocess.Popen(args, close_fds=True, startupinfo=si)
            end = time.time() + 20
            gone = 0.0
            while time.time() < end:
                if self.proc.poll() is not None and not port_file.exists():
                    # (Chrome may start itself again - e.g. after an update - and that copy writes the file)
                    gone = gone or time.time()
                    if time.time() - gone > 5:
                        raise BrowserError(f"{self.name} closed right away - maybe another copy uses my profile")
                try:
                    lines = port_file.read_text(encoding="utf-8").split("\n")
                    if len(lines) >= 2 and lines[0].strip().isdigit():
                        break
                except OSError:
                    pass
                time.sleep(0.1)
            else:
                self.stop()
                raise BrowserError(f"{self.name} didn't open its control connection (a company policy may block it)")
            self.cdp = CDP(f"ws://127.0.0.1:{lines[0].strip()}{lines[1].strip()}")
            self.visible = visible
            self._ua = str(self.cdp.send("Browser.getVersion").get("userAgent", "")).replace("Headless", "")
            self.target, self._sessions = None, {}
            pages = self._pages()
            for i, url in enumerate(u for u in keep if u and u != "about:blank"):
                if i == 0 and pages:
                    self.target = pages[0]["targetId"]
                    self.navigate(url, wait=False)
                else:
                    self.new_tab(url, wait=False)
            if self.target is None and pages:
                self.target = pages[0]["targetId"]
            log.info("cat browser started (%s, %s)", self.name, "shown" if visible else "hidden")

    def stop(self) -> None:
        with self._lock:
            if self.cdp is not None:
                try:
                    self.cdp.send("Browser.close", timeout=3)
                except BrowserError:
                    pass
                self.cdp.close()
                self.cdp = None
            if self.proc is not None:
                try:
                    self.proc.wait(5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                self.proc = None
            self._sessions = {}

    def ensure(self) -> None:
        if not self.running:
            self.start(self.visible)

    # -- tabs ---------------------------------------------------------------------------
    def _pages(self) -> list[dict]:
        assert self.cdp is not None
        return [t for t in self.cdp.send("Target.getTargets").get("targetInfos", []) if t.get("type") == "page"]

    def tabs(self) -> list[dict]:
        if not self.running:
            return []
        return [{"id": t["targetId"], "title": t.get("title", ""), "url": t.get("url", ""),
                 "current": t["targetId"] == self.target} for t in self._pages()]

    def _session(self) -> str:
        self.ensure()
        assert self.cdp is not None
        pages = {t["targetId"] for t in self._pages()}
        if self.target not in pages:
            self.target = next(iter(pages), None)
            if self.target is None:
                self.target = self.cdp.send("Target.createTarget", {"url": "about:blank"})["targetId"]
        sid = self._sessions.get(self.target)
        if sid is None:
            sid = self.cdp.send("Target.attachToTarget", {"targetId": self.target, "flatten": True})["sessionId"]
            self._sessions[self.target] = sid
            for m, p in (("Page.enable", {}), ("Runtime.enable", {}),
                         ("Emulation.setUserAgentOverride", {"userAgent": self._ua}) if self._ua else ("", {})):
                if m:
                    self.cdp.send(m, p, sid)
            if not self.visible:
                self.cdp.send("Emulation.setDeviceMetricsOverride", {"width": VIEW_W, "height": VIEW_H,
                                                                     "deviceScaleFactor": 1, "mobile": False}, sid)
        return sid

    def call(self, method: str, params: dict | None = None, timeout: float = 20.0) -> dict:
        with self._lock:
            sid = self._session()
            assert self.cdp is not None
            return self.cdp.send(method, params, sid, timeout)

    def new_tab(self, url: str, wait: bool = True) -> None:
        self.ensure()
        assert self.cdp is not None
        self.target = self.cdp.send("Target.createTarget", {"url": url})["targetId"]
        if wait:
            self.wait_loaded()

    def switch(self, n: int) -> dict:
        tabs = self.tabs()
        if not 1 <= n <= len(tabs):
            raise BrowserError(f"there's no tab {n} (I have {len(tabs)})")
        self.target = tabs[n - 1]["id"]
        if self.visible and self.cdp is not None:
            self.cdp.send("Target.activateTarget", {"targetId": self.target})
        return tabs[n - 1]

    def close_tab(self, n: int | None = None) -> None:
        tabs = self.tabs()
        tid = tabs[n - 1]["id"] if n and 1 <= n <= len(tabs) else self.target
        if tid and self.cdp is not None:
            self.cdp.send("Target.closeTarget", {"targetId": tid})
            self._sessions.pop(tid, None)
            if tid == self.target:
                self.target = None

    # -- the page -------------------------------------------------------------------------
    def navigate(self, url: str, wait: bool = True) -> None:
        res = self.call("Page.navigate", {"url": url})
        if res.get("errorText"):
            raise BrowserError(f"couldn't open {url}: {res['errorText']}")
        if wait:
            self.wait_loaded()

    def history(self, step: int) -> bool:
        h = self.call("Page.getNavigationHistory")
        i = int(h.get("currentIndex", 0)) + step
        entries = h.get("entries") or []
        if not 0 <= i < len(entries):
            return False
        self.call("Page.navigateToHistoryEntry", {"entryId": entries[i]["id"]})
        self.wait_loaded()
        return True

    def reload(self) -> None:
        self.call("Page.reload")
        self.wait_loaded()

    def eval(self, js: str, timeout: float = 10.0) -> Any:
        res = self.call("Runtime.evaluate", {"expression": js, "returnByValue": True, "awaitPromise": True},
                        timeout=timeout)
        if res.get("exceptionDetails"):
            raise BrowserError("the page refused that")
        return (res.get("result") or {}).get("value")

    def wait_loaded(self, seconds: float = 15.0) -> None:
        end = time.time() + seconds
        time.sleep(0.2)
        while time.time() < end:
            try:
                if self.eval("document.readyState", timeout=3) == "complete":
                    return
            except BrowserError:
                pass
            time.sleep(0.2)

    def info(self) -> dict:
        return self.eval("({title: document.title, url: location.href})") or {}

    def text(self, limit: int = 20000) -> str:
        return str(self.eval(f"(document.body ? document.body.innerText : '').slice(0, {int(limit)})") or "")

    def size(self) -> tuple[int, int]:
        """What a screenshot shows, in CSS pixels (scroll bars included) - the coordinates of the
        pictures and of the input methods below."""
        v = self.eval("[innerWidth, innerHeight]") or []
        return (int(v[0]), int(v[1])) if len(v) == 2 and v[0] and v[1] else (VIEW_W, VIEW_H)

    def screenshot(self) -> bytes:
        data = self.call("Page.captureScreenshot", {"format": "png"}, timeout=15)["data"]
        return base64.b64decode(data)

    def elements(self, limit: int = 80) -> list[list]:
        """The clickable elements, with their place in the picture (also when zoomed in)."""
        return list(self.eval(_JS_ELEMENTS.replace("LIMIT", str(int(limit)))) or [])

    # -- input (all inside the page; x/y = where it is in the picture) ---------------------
    def _to_page(self) -> Any:
        """Picture -> page coordinates: after a pinch zoom the picture shows the zoomed-in part,
        but input lands where the page itself (its layout) has that point."""
        v = self.eval("window.visualViewport ? [visualViewport.scale, visualViewport.offsetLeft, "
                      "visualViewport.offsetTop] : [1, 0, 0]") or [1, 0, 0]
        s, ox, oy = (float(v[0]) or 1.0), float(v[1]), float(v[2])
        if abs(s - 1.0) < 1e-3 and not ox and not oy:
            return lambda x, y: (x, y)
        return lambda x, y: (x / s + ox, y / s + oy)

    def mouse(self, kind: str, x: float, y: float, button: str = "none", count: int = 0, buttons: int = 0,
              mods: int = 0, page: Any = None) -> None:
        px, py = (page or self._to_page())(x, y)
        self.call("Input.dispatchMouseEvent", {"type": kind, "x": px, "y": py, "button": button, "clickCount": count,
                                               "buttons": buttons, "modifiers": mods})

    def click(self, x: float, y: float, button: str = "left", count: int = 1, hold: float = 0.0,
              mods: int = 0) -> None:
        bit = {"left": 1, "right": 2, "middle": 4, "back": 8, "forward": 16}[button]
        page = self._to_page()
        self.mouse("mouseMoved", x, y, mods=mods, page=page)
        for n in range(1, max(1, count) + 1):
            self.mouse("mousePressed", x, y, button, n, bit, mods, page)
            if hold:
                time.sleep(hold)
            self.mouse("mouseReleased", x, y, button, n, 0, mods, page)

    def drag(self, points: list[tuple[float, float]], seconds: float, button: str = "left", mods: int = 0) -> None:
        bit = {"left": 1, "right": 2, "middle": 4}[button]
        page = self._to_page()
        (x0, y0) = points[0]
        self.mouse("mouseMoved", x0, y0, mods=mods, page=page)
        self.mouse("mousePressed", x0, y0, button, 1, bit, mods, page)
        steps: list[tuple[float, float]] = []
        for (ax, ay), (bx, by) in zip(points, points[1:]):
            n = max(2, int(((bx - ax) ** 2 + (by - ay) ** 2) ** 0.5 / 12))
            steps += [(ax + (bx - ax) * i / n, ay + (by - ay) * i / n) for i in range(1, n + 1)]
        pause = max(0.0, seconds / max(1, len(steps)))
        try:
            for x, y in steps:
                self.mouse("mouseMoved", x, y, button, 0, bit, mods, page)
                time.sleep(pause)
        finally:
            ex, ey = steps[-1] if steps else (x0, y0)
            self.mouse("mouseReleased", ex, ey, button, 1, 0, mods, page)

    def wheel(self, x: float, y: float, dx: float, dy: float, mods: int = 0) -> None:
        px, py = self._to_page()(x, y)
        self.call("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": px, "y": py, "deltaX": dx, "deltaY": dy,
                                               "modifiers": mods})

    def pinch(self, x: float, y: float, scale: float) -> None:
        px, py = self._to_page()(x, y)
        self.call("Input.synthesizePinchGesture", {"x": px, "y": py, "scaleFactor": scale, "relativeSpeed": 800},
                  timeout=15)

    def insert_text(self, text: str) -> None:
        self.call("Input.insertText", {"text": text})

    def key(self, vks: list[int], hold: float = 0.0) -> None:
        mods_list = [k for k in vks if k in _MOD_BITS]
        main = [k for k in vks if k not in _MOD_BITS] or mods_list[-1:]
        mods = sum(_MOD_BITS[k] for k in set(mods_list))
        shift = 0x10 in mods_list
        for k in mods_list:
            key, code, _t = _key_names(k, shift)
            self.call("Input.dispatchKeyEvent", {"type": "rawKeyDown", "key": key, "code": code,
                                                 "windowsVirtualKeyCode": k, "modifiers": mods})
        for k in main:
            key, code, text = _key_names(k, shift)
            typed = bool(text) and not mods & (1 | 2 | 4)
            p = {"type": "keyDown" if typed else "rawKeyDown", "key": key, "code": code, "windowsVirtualKeyCode": k,
                 "modifiers": mods}
            if typed:
                p["text"] = p["unmodifiedText"] = text
            self.call("Input.dispatchKeyEvent", p)
        if hold:
            time.sleep(hold)
        for k in reversed(main):
            key, code, _t = _key_names(k, shift)
            self.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "code": code,
                                                 "windowsVirtualKeyCode": k, "modifiers": mods})
        for k in reversed(mods_list):
            key, code, _t = _key_names(k, shift)
            self.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "code": code,
                                                 "windowsVirtualKeyCode": k, "modifiers": 0})
