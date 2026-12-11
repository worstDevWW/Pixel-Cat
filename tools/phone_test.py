"""The phone link (developer tool) - offscreen, localhost only, no phone, no firewall change, no admin.

A stand-in phone (this file: TLS, the frames, pinning the PC's certificate like the app does) pairs with the
real app - the pairing code from the "Connect a phone" window, the user's ALLOW - and connects.  Then:
the chat mirrored (messages while the cat streams, cards, the chips, the model, the banner), messages and
files from the phone (an attachment as the AI gets it), the cards answered from the phone (only the card
that waits; ALWAYS only where the PC offers it), stop, new chat, auto/background/work, the workspace picked
among the PC's folders (Pixel Cat's own data refused), its files listed and fetched (nothing outside it),
file cards fetched (never Pixel Cat's own data), pictures' previews, the chat history, the chat's menu
(only the chat - picking a setting does nothing), the model menu and the effort, long-term tasks (a popup
mirrored and answered on the phone), connections and skills (on/off only), the VM's live picture, the
music, notifications, discovery over UDP, the app's download, a wrong token / code / an old code, removing
a phone, and that no secret (API keys, the certificate's password, tokens) ever reaches the phone.
Data in build\\phonetest (APPDATA/LOCALAPPDATA redirected, its own registry key).
Usage:  python tools/phone_test.py
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TEST = ROOT / "build" / "phonetest"
if TEST.exists():
    shutil.rmtree(TEST, ignore_errors=True)
TEST.mkdir(parents=True)


def free_port() -> int:
    """A port that's free for TCP and UDP (the link listens on both)."""
    for _ in range(50):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            p = s.getsockname()[1]
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
                u.bind(("127.0.0.1", p))
            return p
        except OSError:
            continue
    return p


os.environ["APPDATA"] = str(TEST / "roaming")
os.environ["LOCALAPPDATA"] = str(TEST / "local")
os.environ["PIXELCAT_INSTANCE"] = "phonetest"
os.environ["PIXELCAT_NO_ADMIN"] = "1"
os.environ["PIXELCAT_PHONE_BIND"] = "127.0.0.1"
os.environ["PIXELCAT_PHONE_HOSTS"] = "127.0.0.1"
os.environ["PIXELCAT_PHONE_PORT"] = str(free_port())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
APK = TEST / "PixelCat-Android.apk"
APK.write_bytes(b"PK\x03\x04 a stand-in for the phone app " * 100)
os.environ["PIXELCAT_PHONE_APK"] = str(APK)

from PySide6.QtGui import QColor, QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pixelcat import persistence  # noqa: E402
from pixelcat.logsetup import setup_logging  # noqa: E402
from pixelcat.phone import protocol  # noqa: E402

persistence.REG_PATH = r"Software\PixelCatPhoneTest\ProtectedSaves"
SECRET = "sk-ant-THIS-IS-A-SECRET-KEY-1234567890"
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, info: str = "") -> None:
    results.append((name, ok, info))
    print(("PASS " if ok else "FAIL ") + name + (f"  ({info})" if info else ""), flush=True)


class FakePhone:
    """The phone app's side of the link (Link.kt), in Python: TLS pinned to the fingerprint it was given.  All
    reading and writing happens in one thread (a TLS socket isn't for two threads at once)."""

    def __init__(self, port: int, fingerprint: str) -> None:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE                  # (pinned below, like the app)
        raw = socket.create_connection(("127.0.0.1", port), timeout=10)
        self.sock = ctx.wrap_socket(raw)
        der = self.sock.getpeercert(binary_form=True) or b""
        self.pinned = hashlib.sha256(der).hexdigest() == fingerprint
        self.msgs: list[tuple[dict, bytes | None]] = []
        self.raw = bytearray()
        self.closed = False
        self._out: list[bytes] = []
        self._stop = False
        self._lock = threading.Lock()
        self._t = threading.Thread(target=self._io, daemon=True)
        self._t.start()

    def _io(self) -> None:
        buf = bytearray()
        try:
            while not self._stop:
                with self._lock:
                    out, self._out = self._out, []
                if out:
                    self.sock.settimeout(10)
                    for data in out:
                        self.sock.sendall(data)
                self.sock.settimeout(0.02)
                try:
                    chunk = self.sock.recv(1 << 16)
                except (TimeoutError, socket.timeout, ssl.SSLWantReadError):
                    continue
                if not chunk:
                    break
                buf += chunk
                while len(buf) >= 4:
                    (n,) = struct.unpack(">I", buf[:4])
                    if len(buf) < 4 + n:
                        break
                    frame, buf = bytes(buf[:4 + n]), buf[4 + n:]
                    with self._lock:
                        self.raw += frame
                        self.msgs.append(protocol.unpack(frame[4:]))
        except (OSError, ConnectionError, ValueError):
            pass
        self.closed = True

    def send(self, msg: dict, blob: bytes | None = None) -> None:
        self.send_raw(protocol.pack(msg, blob))

    def send_raw(self, data: bytes) -> None:
        with self._lock:
            self._out.append(data)

    def of(self, kind: str) -> list[tuple[dict, bytes | None]]:
        with self._lock:
            return [(m, b) for m, b in self.msgs if m["t"] == kind]

    def last(self, kind: str) -> dict | None:
        got = self.of(kind)
        return got[-1][0] if got else None

    def state(self) -> dict:
        out: dict = {}
        for m, _b in self.of("state"):
            out.update({k: v for k, v in m.items() if k != "t"})
        return out

    def rows(self) -> list[list]:
        rows: list[list] = []
        for m, _b in self.of("msgs"):
            rows = rows[:m["at"]] + m["rows"]
        return rows

    def close(self) -> None:
        self._stop = True
        self._t.join(2)
        try:
            self.sock.close()
        except OSError:
            pass


class FakeMedia:
    """Windows' media sessions, stood in (one player)."""

    def __init__(self) -> None:
        from pixelcat.desktop.media import Track

        self.did: list[tuple] = []
        self.track = Track("Spotify.exe", "Spotify", "Purr Song", "The Cats", "Meow", "playing", 30.0, 200.0,
                           time.monotonic(), 1.0, frozenset({"play", "pause", "toggle", "next", "previous", "seek"}),
                           art=b"\x89PNG fake cover")

    async def read(self) -> list:
        return [self.track]

    async def do(self, source: str, action: str, value: object) -> bool:
        self.did.append((source, action, value))
        return True


def main() -> int:  # noqa: C901 - a linear test
    setup_logging(False)
    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    from pixelcat import settings
    from pixelcat.app import PixelCatApp
    from pixelcat.persistence import SavedState
    from pixelcat.settings import load_config
    from pixelcat.tasks import Task
    from pixelcat.ui import theme

    settings.save_user_setting = lambda k, v: None
    pet = PixelCatApp(app, load_config(), SavedState(autostart_asked=True), selftest=1)
    pet.open_chat = lambda: None                                      # type: ignore[method-assign]  (never shown)
    pet._show_chat_quietly = lambda: None                             # type: ignore[method-assign]
    sent: list[list] = []
    pet._request = lambda: sent.append(list(pet.history))             # type: ignore[method-assign]  (no model)
    pet.creds.set("anthropic:key", SECRET)                            # (a secret that must never reach a phone)
    pet.phone.media_backend = FakeMedia()
    chat = pet._ensure_chat()
    phones: list[FakePhone] = []

    def pump(cond, timeout: float = 15.0) -> bool:  # type: ignore[no-untyped-def]
        end = time.time() + timeout
        while time.time() < end:
            app.processEvents()
            if cond():
                return True
            time.sleep(0.01)
        app.processEvents()
        return bool(cond())

    def connect(fp: str) -> FakePhone:
        ph = FakePhone(pet.phone.port, fp)
        phones.append(ph)
        return ph

    try:
        # ---------------------------------------------------------------- off: nothing listens
        check("the phone link is off by default - nothing listens", not pet.saved.phone_on and not pet.phone.running)

        # ---------------------------------------------------------------- Settings -> Phone -> Connect a phone
        pet._phone_menu("phone:connect")
        win = pet.phone.window
        check("Connect a phone: the window opens, the link listens (localhost here)",
              win is not None and pet.phone.running and pet.saved.phone_on, f"port {pet.phone.port}")
        q = parse_qs(urlparse(win._uri).query)
        fp, code, port = q["f"][0], q["c"][0], int(q["p"][0])
        check("the pairing code has the PC, its address, port, certificate fingerprint and a one-time code",
              q["id"][0] == pet.saved.phone_pc_id and q["h"][0] == "127.0.0.1" and port == pet.phone.port
              and len(fp) == 64 and len(code) >= 12)
        check("the app isn't offered over the Wi-Fi until the user chooses that (USB is the safe way)",
              win._apk_url is None and pet.phone.server._apk is None and win.wifi_btn.isVisibleTo(win))
        win._wifi_download()
        url = win._apk_url or ""
        try:
            data = urllib.request.urlopen(url, timeout=5).read()
        except OSError as exc:
            data = repr(exc).encode()
        check("the window offers the phone app (the APK) for the phone's browser", data == APK.read_bytes(), url)
        try:
            urllib.request.urlopen(url.rsplit("/", 2)[0] + "/guess/PixelCat.apk", timeout=5)
            guessed = True
        except urllib.error.HTTPError:
            guessed = False
        check("...only at its random address", not guessed)

        # nonsense before signing in: a big first frame, too many connections
        big = FakePhone(pet.phone.port, fp)
        phones.append(big)
        big.send_raw(struct.pack(">I", 3 * 1024 * 1024) + b"J")
        pump(lambda: big.closed, 10)
        check("a big first frame (before signing in) is refused - the connection closes", big.closed)
        crowd = [FakePhone(pet.phone.port, fp) for _ in range(6)]
        phones.extend(crowd)
        pump(lambda: sum(1 for c in crowd if c.closed) >= 2, 10)
        check("...and too many connections that don't sign in are closed", sum(1 for c in crowd if c.closed) >= 2,
              f"{sum(1 for c in crowd if c.closed)} of 6 closed")
        for c in crowd:
            c.close()
        pet.phone.server._fails.clear()               # (the test's own nonsense doesn't count against the next steps)

        # a phone that asks to pair and goes away before the user answers: nothing is paired
        ghost = connect(fp)
        ghost.send({"t": "pair", "code": code, "name": "Ghost", "app": "1.0", "proto": 1})
        pump(lambda: bool(win._asking))
        ghost.close()
        pump(lambda: not win._asking and not pet.phone.pending, 10)
        check("a phone that went away while the PC asked: the question goes, nothing is paired",
              not win._asking and not pet.phone.pending and not pet.phone.phones.all())
        code = parse_qs(urlparse(win._uri).query)["c"][0]

        # pairing: a wrong code, then the right one - the user decides
        ph = connect(fp)
        check("the phone pins the PC's certificate (its SHA-256 is the one in the code)", ph.pinned)
        ph.send({"t": "pair", "code": "wrong-code", "name": "Evil", "app": "1.0", "proto": 1})
        pump(lambda: ph.last("denied") is not None)
        check("a wrong pairing code is refused", (ph.last("denied") or {}).get("why") == "code")
        ph = connect(fp)
        ph.send({"t": "pair", "code": code, "name": "Test Phone\u0000\n", "app": "1.0", "proto": 1})
        pump(lambda: bool(win._asking))
        check("the right code: the PC asks the user (nothing is paired yet)", bool(win._asking)
              and not pet.phone.phones.all())
        old = parse_qs(urlparse(win._uri).query)["c"][0]
        check("...and the code changed (it works once)", old != code)
        win.allow_first(True)
        pump(lambda: ph.last("paired") is not None)
        paired = ph.last("paired") or {}
        check("ALLOW: the phone is paired and gets its token", bool(paired.get("token")) and paired.get("fp") == fp
              and len(pet.phone.phones.all()) == 1 and pet.phone.phones.all()[0].name == "Test Phone")
        token, device = paired["token"], paired["device"]
        stored = json.dumps(pet.creds.get(f"phone:dev:{device}"))
        check("the PC keeps only the token's hash (keys.dat), the save only the phone's name",
              token not in stored and token not in json.dumps(pet.saved.phones)
              and hashlib.sha256(token.encode()).hexdigest() in stored)
        ph3 = connect(fp)
        ph3.send({"t": "pair", "code": code, "name": "Late", "app": "1.0", "proto": 1})
        pump(lambda: ph3.last("denied") is not None)
        check("the used code doesn't work again", ph3.last("denied") is not None)
        ph4 = connect(fp)
        ph4.send({"t": "pair", "code": old, "name": "No", "app": "1.0", "proto": 1})
        pump(lambda: bool(win._asking))
        win.allow_first(False)
        pump(lambda: ph4.last("denied") is not None)
        check("NO: not paired", ph4.last("denied") is not None and len(pet.phone.phones.all()) == 1)

        # ---------------------------------------------------------------- connecting
        bad = connect(fp)
        bad.send({"t": "hello", "device": device, "token": token + "x", "app": "1.0", "proto": 1})
        pump(lambda: bad.last("denied") is not None)
        check("a wrong token is refused", (bad.last("denied") or {}).get("why") == "unknown")
        win.close()
        pump(lambda: pet.phone.window is None)
        check("closing the window: the link keeps listening for the paired phone, the download stops",
              pet.phone.running and pet.phone.window is None)
        try:
            urllib.request.urlopen(url, timeout=5)
            still = True
        except (urllib.error.URLError, OSError):
            still = False
        check("...the app isn't offered any more", not still)
        ph = connect(fp)
        ph.send({"t": "hello", "device": device, "token": token, "app": "1.0", "proto": 1})
        pump(lambda: ph.last("welcome") is not None and ph.last("theme") is not None and ph.last("state") is not None and bool(ph.rows()))
        th = ph.last("theme") or {}
        st0 = ph.state()
        check("connected: welcome, the look (style, icons, pixel font) and the chat's state",
              bool(ph.last("welcome")) and th.get("style", {}).get("accent") == theme.current().accent
              and "send" in th.get("icons", {}) and "A" in th.get("glyphs", {}) and "busy" in st0)
        check("the greeting is mirrored", ph.rows()[:1] == [["cat", chat.msgs[0].text]])
        check("the PC knows who's connected", pet.phone.connected() == ["Test Phone"])

        # ---------------------------------------------------------------- the chat, mirrored
        ph.send({"t": "send", "text": "hello from the phone", "cid": 1})
        pump(lambda: ph.last("sent") is not None and len(sent) == 1)
        check("a message from the phone goes to the AI like one typed on the PC",
              (ph.last("sent") or {}).get("ok") and pet.history[-1]["content"] == "hello from the phone"
              and chat.msgs[-1].text == "hello from the phone")
        chat.begin_cat()
        chat.append_cat("Mrrow, ")
        pump(lambda: ph.state().get("busy") and ph.rows()[-1] == ["cat", "Mrrow, "])
        chat.append_cat("streaming works")
        pump(lambda: ph.rows()[-1] == ["cat", "Mrrow, streaming works"])
        n = len(ph.of("msgs"))
        check("the cat's answer streams to the phone (only what changed)", ph.rows()[-1][1].endswith("works")
              and all(len(m["rows"]) <= 2 for m, _b in ph.of("msgs")[2:n]))
        ph.send({"t": "send", "text": "while busy", "cid": 2})
        pump(lambda: any(m.get("cid") == 2 for m, _b in ph.of("sent")))
        check("while the cat works a message waits (like on the PC)",
              next(m for m, _b in ph.of("sent") if m.get("cid") == 2)["ok"] is False)
        stopped: list = []
        real_cancel = pet._cancel_chat
        pet._cancel_chat = lambda: (stopped.append(1), real_cancel())  # type: ignore[method-assign]
        chat.stop_requested.disconnect()
        chat.stop_requested.connect(pet._cancel_chat)
        ph.send({"t": "stop"})
        pump(lambda: bool(stopped))
        check("STOP on the phone stops the cat", bool(stopped) and not chat._busy)

        # ---------------------------------------------------------------- cards
        got: list[str] = []
        chat.ask_confirm("close Notepad", got.append, allow_always=False)
        pump(lambda: (ph.state().get("confirm") or {}).get("text") == "close Notepad")
        card = ph.state()["confirm"]
        ph.send({"t": "answer", "card": card["id"] - 1, "answer": "yes"})
        ph.send({"t": "answer", "card": card["id"], "answer": "always"})
        pump(lambda: len(ph.of("toast")) >= 2)
        check("an old card's answer and ALWAYS (not offered) don't answer the card", not got and chat._confirm_cb)
        ph.send({"t": "answer", "card": card["id"], "answer": "yes"})
        pump(lambda: got == ["yes"] and ph.state().get("confirm") is None)
        check("YES on the phone answers the card, it's gone on both", got == ["yes"] and chat._confirm_cb is None
              and ph.state().get("confirm") is None)
        chat.ask_confirm("write the file", got.append, allow_always=True)
        pump(lambda: (ph.state().get("confirm") or {}).get("always") is True)
        ph.send({"t": "answer", "card": ph.state()["confirm"]["id"], "answer": "always"})
        pump(lambda: got[-1:] == ["always"])
        check("ALWAYS where the PC offers it", got[-1:] == ["always"])
        chat.ask_choice("<b>Which?</b>", [("a", "OPTION A"), ("b", "OPTION B")], got.append)
        pump(lambda: ph.state().get("choice") is not None)
        ch = ph.state()["choice"]
        ph.send({"t": "answer", "card": ch["id"], "answer": "zzz"})
        ph.send({"t": "answer", "card": ch["id"], "answer": "b"})
        pump(lambda: got[-1:] == ["b"])
        check("a card with its own answers: only its options", got[-1:] == ["b"] and ch["options"][0] == ["a", "OPTION A"])

        # ---------------------------------------------------------------- chips
        ph.send({"t": "toggle", "what": "auto"})
        pump(lambda: ph.state().get("auto") is True and "Auto mode ON" in ph.rows()[-1][1])
        check("Auto on the phone: auto mode, told in the chat", pet.saved.auto_mode and "Auto mode ON" in ph.rows()[-1][1])
        ph.send({"t": "toggle", "what": "auto"})
        ph.send({"t": "toggle", "what": "background"})
        pump(lambda: ph.state().get("background") is True and ph.state().get("auto") is False)
        check("Background on the phone", pet.saved.background_mode and not pet.saved.auto_mode)
        ph.send({"t": "toggle", "what": "background"})

        # ---------------------------------------------------------------- work mode: the PC's folders
        work = Path(os.environ["USERPROFILE"]).resolve()
        ws = TEST / "workspace"
        (ws / "sub").mkdir(parents=True)
        (ws / "notes.txt").write_text("the phone reads this", encoding="utf-8")
        img = QImage(400, 300, QImage.Format.Format_RGB32)
        img.fill(QColor("#ff8fab"))
        img.save(str(ws / "drawing.png"))
        ph.send({"t": "toggle", "what": "work"})
        pump(lambda: ph.last("pick_folder") is not None)
        check("Work on the phone: the folder is picked on the phone (no dialog on the PC)",
              ph.last("pick_folder") is not None and not pet.workspace)
        ph.send({"t": "dirs", "path": ""})
        pump(lambda: ph.last("dirs") is not None)
        roots = (ph.last("dirs") or {}).get("entries") or []
        check("...among the PC's folders: Documents, Desktop..., the drives", any(r["name"] == "Documents" for r in roots)
              and any(len(r["path"]) <= 4 for r in roots), f"{len(roots)} places")
        folders = TEST / "folders"
        for sub in ("alpha", "beta"):
            (folders / sub).mkdir(parents=True)
        (folders / "a file.txt").write_text("x", encoding="utf-8")
        ph.send({"t": "dirs", "path": str(folders)})
        pump(lambda: (ph.last("dirs") or {}).get("path") == str(folders))
        d = ph.last("dirs") or {}
        names = [e["name"] for e in d.get("entries", [])]
        check("a folder lists its folders only, and says whether it can be the workspace",
              names == ["alpha", "beta"] and d.get("ok") is True, str(names))
        ph.send({"t": "dirs", "path": str(TEST / "roaming")})
        pump(lambda: (ph.last("dirs") or {}).get("path") == str(TEST / "roaming"))
        d = ph.last("dirs") or {}
        check("...never Pixel Cat's own data folder", "PixelCat" not in [e["name"] for e in d.get("entries", [])]
              and d.get("ok") is False)
        ph.send({"t": "dirs", "path": str(work)})
        pump(lambda: (ph.last("dirs") or {}).get("path") == str(work))
        check("the whole user folder can't be the workspace (said why)", (ph.last("dirs") or {}).get("ok") is False
              and "user folder" in (ph.last("dirs") or {}).get("why", ""))
        ph.send({"t": "workspace", "path": str(TEST / "roaming" / "PixelCat")})
        pump(lambda: bool(ph.of("toast")) and ph.of("toast")[-1][0]["text"].startswith("That folder holds"))
        check("Pixel Cat's own data can't be the workspace", pet.workspace is None)
        ph.send({"t": "workspace", "path": str(ws)})
        pump(lambda: (ph.state().get("workspace") or {}).get("name") == "workspace")
        check("the folder picked on the phone is the chat's workspace", pet.workspace == str(ws.resolve()))
        ph.send({"t": "ls", "path": ""})
        pump(lambda: ph.last("ls") is not None)
        ls = ph.last("ls") or {}
        check("the workspace's files (folders first)", [e["name"] for e in ls.get("entries") or []]
              == ["sub", "drawing.png", "notes.txt"])
        ph.send({"t": "ls", "path": str(TEST)})
        pump(lambda: len(ph.of("ls")) >= 2)
        check("...nothing outside it", (ph.last("ls") or {}).get("entries") is None)
        ph.send({"t": "get", "req": 7, "path": str(ws / "notes.txt")})
        pump(lambda: any(m.get("req") == 7 and m.get("last") for m, _b in ph.of("file")))
        body = b"".join(b or b"" for m, b in ph.of("file") if m.get("req") == 7)
        check("a workspace file comes to the phone", body == b"the phone reads this")
        ph.send({"t": "get", "req": 8, "path": str(TEST / "roaming" / "PixelCat" / "keys.dat")})
        pump(lambda: any(m.get("req") == 8 for m, _b in ph.of("file_error")))
        check("...a file outside the workspace doesn't", not any(m.get("req") == 8 for m, _b in ph.of("file")))
        ph.send({"t": "thumb", "path": str(ws / "drawing.png")})
        pump(lambda: ph.last("thumb") is not None)
        tb = ph.of("thumb")[-1]
        pic = QImage.fromData(tb[1] or b"")
        check("a picture's preview", tb[0].get("ok") and pic.width() == 400 and pic.height() == 300)

        # ---------------------------------------------------------------- file cards
        keys = TEST / "roaming" / "PixelCat" / "keys.dat"
        chat.add_results([str(ws / "drawing.png"), str(keys)], "Your drawing")
        pump(lambda: any(r[0] == "files" for r in ph.rows()))
        row = json.loads(next(r[1] for r in reversed(ph.rows()) if r[0] == "files"))
        f0, f1 = row["files"][0], row["files"][-1]
        check("a file card: name, size, a key to fetch it - no path to use", f0["name"] == "drawing.png"
              and f0["exists"] and f0["picture"] and len(f0["key"]) == 16)
        check("Pixel Cat's own data in a card isn't offered to the phone", f1["name"] == "keys.dat" and not f1["exists"])
        ph.send({"t": "get", "req": 9, "key": f0["key"]})
        pump(lambda: any(m.get("req") == 9 and m.get("last") for m, _b in ph.of("file")))
        body = b"".join(b or b"" for m, b in ph.of("file") if m.get("req") == 9)
        check("a card's file is saved on the phone", body == (ws / "drawing.png").read_bytes())
        ph.send({"t": "get", "req": 10, "key": f1["key"]})
        pump(lambda: any(m.get("req") == 10 for m, _b in ph.of("file_error")))
        check("...never Pixel Cat's own data", not any(m.get("req") == 10 for m, _b in ph.of("file")))

        # ---------------------------------------------------------------- attachments from the phone
        text = "line one\nline two\n" * 50
        ph.send({"t": "upload", "id": "u1", "name": "../../evil/notes.md", "size": len(text), "last": False},
                text[:300].encode())
        ph.send({"t": "upload", "id": "u1", "last": True}, text[300:].encode())
        pump(lambda: ph.last("uploaded") is not None)
        check("a file from the phone is read like an attached one", (ph.last("uploaded") or {}).get("label")
              == "📎 notes.md")
        ph.send({"t": "upload", "id": "u2", "name": "big.bin", "size": 99 * 2 ** 20, "last": True}, b"x")
        pump(lambda: ph.last("upload_error") is not None)
        check("...too big is refused", ph.last("upload_error") is not None)
        waiting: list[str] = []
        chat.ask_confirm("download a model for this chat", waiting.append)   # (a card waits - the cat isn't busy)
        n = len(sent)
        ph.send({"t": "send", "text": "read this", "files": ["u1"], "cid": 30})
        pump(lambda: any(m.get("cid") == 30 for m, _b in ph.of("sent")))
        check("a message refused while a card waits: the phone's file stays for the next try",
              next(m for m, _b in ph.of("sent") if m.get("cid") == 30)["ok"] is False and "u1" in
              pet.phone.sessions[next(iter(pet.phone.sessions))].uploads and len(sent) == n)
        chat._answer("no")
        ph.send({"t": "send", "text": "read this", "files": ["u1"], "pc_files": [str(ws / "notes.txt"), str(keys)],
                 "cid": 3})
        pump(lambda: len(sent) > n)
        content = pet.history[-1]["content"]
        check("a message with the phone's file and a workspace file: the AI gets their text",
              "line two" in content and "the phone reads this" in content and "keys.dat" not in content)
        check("...and the phone's file is used up", "u1" not in pet.phone.sessions[next(iter(pet.phone.sessions))]
              .uploads)
        pet._end_task()

        # ---------------------------------------------------------------- the menu: the chat, never the settings
        ph.send({"t": "menu", "which": "chat"})
        pump(lambda: ph.last("menu") is not None)
        menu = ph.last("menu") or {}

        def keys_of(items: list) -> set:
            out = set()
            for it in items:
                out.add(it["key"])
                out |= keys_of(it.get("children") or [])
            return out

        mk = keys_of(menu.get("items") or [])
        check("the chat's menu on the phone: the chat, tasks, connections, skills - no settings",
              {"chat:new", "chat:work", "chat:tasks", "chat:conns", "chat:skills"} <= mk
              and not any(k.startswith(("set_", "style:", "model:", "ext:", "vm:", "phone:on", "conn:add",
                                        "skill:add", "export", "import")) for k in mk), f"{len(mk)} items")
        before = theme.choice("style")
        ph.send({"t": "pick", "which": "chat", "key": "style:midnight"})
        ph.send({"t": "pick", "which": "chat", "key": "automode"})
        ph.send({"t": "pick", "which": "chat", "key": "quit"})
        ph.send({"t": "nonsense"})
        ph.send({"t": "menu", "which": "chat"})
        pump(lambda: len(ph.of("menu")) >= 2)
        check("picking a setting from the phone does nothing (style, auto mode, quit)",
              theme.choice("style") == before and not pet.saved.auto_mode and not pet._quitting)
        n_msgs = len(chat.msgs)
        ph.send({"t": "pick", "which": "chat", "key": "chat:new"})
        pump(lambda: len(chat.msgs) == 1)
        check("New chat from the phone's menu", len(chat.msgs) == 1 and n_msgs > 1 and pet.workspace is None)
        ph.send({"t": "send", "text": "/getmodel", "cid": 4})
        pump(lambda: any(m.get("cid") == 4 for m, _b in ph.of("sent")))
        check("a command that changes a setting is refused on the phone", not pet.saved.model_download_ok)

        # model and effort
        ph.send({"t": "menu", "which": "model"})
        pump(lambda: any(m["which"] == "model" for m, _b in ph.of("menu")))
        mm = next(m for m, _b in reversed(ph.of("menu")) if m["which"] == "model")
        levels = [k for k in keys_of(mm["items"]) if k.startswith("chateffort:")]
        check("the model menu on the phone: this chat's model and effort", "chatmodel:default" in keys_of(mm["items"])
              and bool(levels))
        lvl = next((k for k in reversed(levels) if k not in ("chateffort:default", "chateffort:none")), "")
        ph.send({"t": "pick", "which": "model", "key": lvl})
        pump(lambda: pet.chat_effort == lvl.split(":")[1] and ph.state().get("model", {}).get("temp") is True)
        check("...the effort picked on the phone", pet.chat_effort == lvl.split(":")[1]
              and ph.state().get("model", {}).get("temp") is True,
              f"{lvl} -> {pet.chat_effort}, chip {ph.state().get('model')}")
        ph.send({"t": "menu", "which": "usage"})
        pump(lambda: any(m["which"] == "usage" for m, _b in ph.of("menu")))
        um = next(m for m, _b in reversed(ph.of("menu")) if m["which"] == "usage")
        check("usage and context on the phone (no 'limits and sign-in' - that's a setting)",
              any(i["key"] == "usage:ctx" for i in um["items"]) and "usage:limits" not in keys_of(um["items"]))

        # ---------------------------------------------------------------- long-term tasks: a popup on the phone
        t = Task(0, "Water the plants", "Remind me to water the plants", "schedule", time="09:00")
        pet._add_task(t, False)
        ph.send({"t": "menu", "which": "chat"})
        pump(lambda: f"task:delete:{t.id}" in keys_of((ph.last("menu") or {}).get("items") or []))
        ph.send({"t": "pick", "which": "chat", "key": f"task:on:{t.id}"})
        pump(lambda: not t.enabled)
        check("a long-term task paused from the phone", not t.enabled)
        ph.send({"t": "pick", "which": "chat", "key": f"task:delete:{t.id}"})
        pump(lambda: ph.last("popup") is not None)
        pop = ph.last("popup") or {}
        check("Delete: the PC's question comes to the phone too", pop.get("title") == "Delete the task?"
              and pop.get("ok") == "DELETE")
        ph.send({"t": "popup_answer", "id": pop["id"], "ok": True})
        pump(lambda: pet.tasks.get(t.id) is None and ph.last("popup_close") is not None)
        check("...answered on the phone: deleted, the popup gone on both", pet.tasks.get(t.id) is None
              and not pet._popups)
        ph.send({"t": "pick", "which": "chat", "key": "task:new"})
        pump(lambda: ph.last("draft") is not None)
        check("New long-term task: the phone's message box", (ph.last("draft") or {}).get("text")
              == "New long-term task: ")

        # ---------------------------------------------------------------- the chat history
        ph.send({"t": "send", "text": "remember the purple cat", "cid": 5})
        pump(lambda: any(m.get("cid") == 5 for m, _b in ph.of("sent")))
        pet._end_task()
        pet.save()
        first = pet._chat_id
        pet.new_chat()
        ph.send({"t": "history", "q": "purple"})
        pump(lambda: ph.last("history") is not None)
        hist = ph.last("history") or {}
        check("the chat history on the phone (searched)", [i["id"] for i in hist.get("items", [])] == [first])
        ph.send({"t": "history_open", "id": first})
        pump(lambda: pet._chat_id == first and any("purple" in r[1] for r in ph.rows()))
        check("a saved chat opened from the phone", pet._chat_id == first)

        # ---------------------------------------------------------------- the VM's picture, music, notifications
        ph.send({"t": "vm_watch", "on": True})
        pump(lambda: pet.phone.wants_vm())
        pet.phone.vm_frame(b"\xff\xd8 a jpeg")
        pump(lambda: ph.last("vmframe") is not None)
        check("the VM's live picture while the phone watches", ph.of("vmframe")[-1][1] == b"\xff\xd8 a jpeg")
        ph.send({"t": "vm_watch", "on": False})
        pump(lambda: not pet.phone.wants_vm())
        ph.send({"t": "music_watch", "on": True})
        pump(lambda: ph.last("music") is not None and ph.last("art") is not None)
        mu = (ph.last("music") or {}).get("tracks") or [{}]
        check("what plays on the PC, with its cover", mu[0].get("title") == "Purr Song"
              and ph.of("art")[-1][1] == b"\x89PNG fake cover")
        ph.send({"t": "music", "source": "Spotify.exe", "action": "next"})
        pump(lambda: ("Spotify.exe", "next", None) in pet.phone.media_backend.did)
        check("...its buttons work from the phone", ("Spotify.exe", "next", None) in pet.phone.media_backend.did)
        ph.send({"t": "music", "source": "Spotify.exe", "action": "format_c"})
        ph.send({"t": "music_watch", "on": False})
        from PySide6.QtWidgets import QSystemTrayIcon

        pet._tray_message("Pixel Cat 🐾", "Your download is done", QSystemTrayIcon.MessageIcon.Information, 1000)
        pump(lambda: ph.last("notify") is not None)
        check("the cat's notifications reach the phone", (ph.last("notify") or {}).get("text") == "Your download is done")

        # ---------------------------------------------------------------- discovery
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
            u.settimeout(3)
            u.sendto(f"PXCAT1 DISCOVER {pet.saved.phone_pc_id}".encode(), ("127.0.0.1", pet.phone.port))
            try:
                answer = u.recvfrom(200)[0].decode()
            except OSError:
                answer = ""
            u.sendto(b"PXCAT1 DISCOVER someoneelse", ("127.0.0.1", pet.phone.port))
            try:
                other = u.recvfrom(200)[0].decode()
            except OSError:
                other = ""
        check("the phone finds its PC over UDP (only this PC's id is answered)",
              answer == f"PXCAT1 HERE {pet.saved.phone_pc_id} {pet.phone.port}" and not other, f"{answer!r} {other!r} port {pet.phone.port}")

        # ---------------------------------------------------------------- the look follows the PC
        n = len(ph.of("theme"))
        pet._set_look("style", "midnight")
        pump(lambda: len(ph.of("theme")) > n)
        check("another style on the PC: the phone gets it", (ph.last("theme") or {}).get("style", {}).get("key")
              == "midnight")

        # ---------------------------------------------------------------- secrets
        raw = bytes().join(bytes(p.raw) for p in phones)
        tls_pw = str(pet.creds.get("phone:tls") or "")
        leaks = [n for n, s in (("API key", SECRET), ("certificate password", tls_pw),
                                ("token hash", hashlib.sha256(token.encode()).hexdigest())) if s and s.encode() in raw]
        check("no secret ever reached a phone (API keys, the certificate's password, token hashes)", not leaks,
              ", ".join(leaks) or f"{len(raw):,} bytes looked at")

        # ---------------------------------------------------------------- removing the phone
        pet.phone.remove_phone(device)
        pump(lambda: ph.closed)
        check("removing the phone: it's cut off, and the link stops listening (no phone, window closed)",
              ph.closed and not pet.phone.phones.all() and not pet.phone.running)
        pet.phone.start()
        again = connect(fp)
        again.send({"t": "hello", "device": device, "token": token, "app": "1.0", "proto": 1})
        pump(lambda: again.last("denied") is not None)
        check("...its token doesn't work any more", again.last("denied") is not None)
        check("the save keeps no phone, keys.dat no token", not pet.saved.phones
              and pet.creds.get(f"phone:dev:{device}") is None)
    finally:
        for p in phones:
            p.close()
        pet.phone.shutdown()
        app.processEvents()
    passed = sum(1 for _n, ok, _i in results if ok)
    print(f"{passed}/{len(results)} checks passed", flush=True)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
