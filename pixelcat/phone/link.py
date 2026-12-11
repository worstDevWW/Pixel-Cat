"""PhoneLink: the paired phones see this PC's chat and work in it (the GUI thread's side of the phone link).

While a phone is connected, the chat's state is compared with what each phone has (``_sync``, every
150 ms - only while one is connected) and only what changed is sent: the messages (from the first one
that changed), the cards, the bars, the chips, the model.  The phone's commands go through the chat's
own handlers - the same cards, the same rules (auto mode, admin rights, command lines, files outside the
workspace) - a tap on the phone is a click here, nothing more.  Only listed commands are taken; menus only
take keys that were sent to that phone; a card's answer names its card (an old answer never answers a newer
one).  The phone gets no settings: the cat's settings stay on this PC (they need its screen, its files or
its secrets), and nothing secret is ever sent.  Popups that come from what the phone did are mirrored to it.
"""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field, replace as dc_replace
from pathlib import Path
from typing import Any

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QImage, QImageReader

from .. import __version__, naming, paths
from ..sprites import effects_art, pixelfont
from ..ui import theme
from ..ui.attachments import MAX_BYTES, MAX_FILES, AttachError, Attachment, read_file
from ..ui.chat import GREETING, RUN_EXT, SUGGESTIONS, _PICTURE_EXT, _size_text
from ..ui.menu import MenuItem
from . import pairing, protocol
from .server import PhoneServer, default_bind, default_port

log = logging.getLogger(__name__)

SYNC_MS = 150
VM_FRAME_S = 0.3
MAX_FILE = 2 * 1024 ** 3
THUMB_SIDE = 720
COMMANDS = {"send", "stop", "answer", "new_chat", "toggle", "workspace", "dirs", "watch_cancel", "menu", "pick",
            "history", "history_open", "history_delete", "history_delete_all", "vm", "vm_watch", "music_watch",
            "music", "ls", "get", "thumb", "popup_answer", "upload", "upload_cancel"}
# the chat's menu on the phone: the chat itself - never the settings
PHONE_MENU = ("chat:new", "chat:history", "chat:work", "chat:tasks", "chat:conns", "chat:skills")
_CONN_KIDS = ("conn:info:", "conn:on:", "conn:test:")
_SKILL_KIDS = ("skill:info:", "skill:on:")
SETTING_COMMANDS = ("/getmodel", "/get model", "/downloadmodel", "/download-model")


class _Events(QObject):
    event = Signal(str, str, object, object)


@dataclass
class _Upload:
    name: str
    size: int
    data: bytearray = field(default_factory=bytearray)
    seq: int = 0
    att: Attachment | None = None


@dataclass
class Session:
    sid: str
    phone: str
    name: str
    rows: list = field(default_factory=list)          # the messages the phone has: [(role, text)]
    state: dict = field(default_factory=dict)         # ...and the rest of the chat's state
    wants_vm: bool = False
    vm_t: float = 0.0
    music: bool = False
    art: set = field(default_factory=set)             # album covers it has
    menus: dict = field(default_factory=dict)         # which menu -> the keys it may pick
    uploads: dict = field(default_factory=dict)       # upload id -> _Upload


def _png(img: QImage) -> str:
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return "data:image/png;base64," + base64.b64encode(bytes(ba.data())).decode("ascii")


def _jpeg(img: QImage, quality: int = 80) -> bytes:
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "JPEG", quality)
    buf.close()
    return bytes(ba.data())


def own_data(p: Path) -> bool:
    """Is it Pixel Cat's own data (keys, logins, the cat's browser)?  Never handed to a phone."""
    try:
        p = p.resolve()
    except OSError:
        return True
    env = os.environ
    for d in (paths.data_dir(), Path(env.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "PixelCat"):
        try:
            d = d.resolve()
        except OSError:
            continue
        if p == d or d in p.parents:
            return True
    return False


def _hidden(entry: os.DirEntry) -> bool:
    if entry.name.startswith((".", "$")) or entry.name in ("desktop.ini", "Thumbs.db"):
        return True
    try:
        return bool(entry.stat(follow_symlinks=False).st_file_attributes & 0x6)      # hidden | system
    except (OSError, AttributeError):
        return False


def apk_path() -> Path | None:
    """The phone app to hand out: in the exe (build.py puts it there), or the app's project next to this one."""
    env = os.environ.get("PIXELCAT_PHONE_APK")
    cands = [Path(env)] if env else []
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        cands.append(Path(bundle) / "phone" / "PixelCat-Android.apk")
    cands.append(paths.app_dir() / "PixelCat-Android.apk")
    cands.append(paths.app_dir().parent / "Pixel Cat Mobile" / "dist" / "PixelCat-Android.apk")
    return next((p for p in cands if p.is_file()), None)


def menu_json(items: list[MenuItem], allowed: set[str]) -> list[dict[str, Any]]:
    out = []
    for it in items:
        d: dict[str, Any] = {"key": it.key, "label": it.label, "icon": it.icon}
        if it.checked is not None:
            d["checked"] = bool(it.checked)
        if it.radio:
            d["radio"] = True
        if it.note:
            d["note"] = it.note
        if it.locked:
            d["locked"] = True
        if it.info:
            d["info"] = True
        if it.bar is not None:
            d["bar"] = round(float(it.bar), 3)
        if it.separator_before:
            d["sep"] = True
        if it.swatch is not None:
            d["swatch"] = it.swatch.name()
        if it.children:
            d["children"] = menu_json(it.children, allowed)
        elif not (it.info or it.locked):
            allowed.add(it.key)
        out.append(d)
    return out


class PhoneLink(QObject):
    changed = Signal()                                # phones connected / paired / removed (menus, the window)

    def __init__(self, app: Any) -> None:
        super().__init__()
        self.app = app
        saved = app.saved
        if not saved.phone_pc_id:
            import secrets

            saved.phone_pc_id = secrets.token_hex(8)
        self.phones = pairing.Phones(saved, app.creds)
        self.identity = pairing.Identity(app.creds)
        self.code = pairing.PairingCode()
        self.server: PhoneServer | None = None
        self.sessions: dict[str, Session] = {}
        self.acting: Session | None = None            # the phone whose command runs right now
        self.window: Any = None                       # the "Connect a phone" window while it's open
        self.pending: dict[str, dict[str, Any]] = {}  # phones that want to pair (the user decides)
        self._handing: dict[str, str] = {}            # allowed: their token is on its way (sid -> phone id)
        self.error = ""
        self.media_backend: Any = None                # (tests: a stand-in for Windows' media sessions)
        self._media: Any = None
        self._ev = _Events()
        self._ev.event.connect(self._on_event, Qt.ConnectionType.QueuedConnection)
        self._timer = QTimer(self)
        self._timer.setInterval(SYNC_MS)
        self._timer.timeout.connect(self._sync)
        self._popups: dict[int, Any] = {}
        self._popup_seq = 0
        self._frows: dict[str, str] = {}              # a files message -> what the phone gets for it
        self.file_paths: dict[str, str] = {}          # file cards' keys -> their paths (what a phone may fetch)
        self._theme: dict[str, Any] | None = None
        self._icons: dict[str, str] | None = None
        theme.on_change(self._theme_changed)

    # ================================================================== running
    @property
    def running(self) -> bool:
        return self.server is not None and self.server.running

    @property
    def port(self) -> int:
        return self.server.port if self.server is not None else 0

    def wanted(self) -> bool:
        return bool(self.app.saved.phone_on) and (bool(self.phones.all()) or self.window is not None)

    def update(self) -> None:
        """Listen while it's wanted (on, and a phone paired or the window open) - not otherwise."""
        if self.wanted() and not self.running:
            self.start()
        elif not self.wanted() and self.server is not None:
            self.stop()

    def start(self) -> bool:
        if self.running:
            return True
        try:
            ctx = self.identity.server_context()
        except Exception as exc:  # noqa: BLE001
            log.exception("phone link: no certificate")
            self.error = f"the certificate can't be made ({exc})"
            return False
        self.server = PhoneServer(ctx, self.app.saved.phone_pc_id, self.phones.check, self._ev.event.emit)
        port = self.server.start(default_bind(), default_port())
        if not port:
            self.error = self.server.error or "no free port"
            self.server = None
            log.warning("phone link: not started (%s)", self.error)
            self.changed.emit()
            return False
        self.error = ""
        self.changed.emit()
        return True

    def stop(self) -> None:
        srv, self.server = self.server, None
        if srv is not None:
            srv.stop()
        self.sessions.clear()
        self.pending.clear()
        for pid in self._handing.values():           # (tokens that never reached their phone)
            self.phones.remove(pid)
        self._handing.clear()
        self._timer.stop()
        self._media_update()
        self.changed.emit()

    def shutdown(self) -> None:
        self.stop()

    # ================================================================== pairing (the window)
    def pair_uri(self) -> str:
        code = self.code.code if self.code.valid else self.code.new()
        hosts = pairing.local_addresses()
        return pairing.pair_uri(self.app.saved.phone_pc_id, pairing.pc_name(), hosts, self.port,
                                self.identity.fingerprint, code)

    def apk_url(self) -> str | None:
        apk = apk_path()
        if apk is None or not self.running or self.server is None:
            return None
        path = self.server.serve_apk(apk)
        hosts = pairing.local_addresses()
        if not path or not hosts:
            return None
        return f"http://{hosts[0]}:{self.server.apk_port}{path}"

    def window_closed(self) -> None:
        self.window = None
        self.code.clear()
        if self.server is not None:
            self.server.serve_apk(None)
        for sid in list(self.pending):
            self.allow(sid, False)
        self.update()

    def allow(self, sid: str, ok: bool) -> None:
        """The user's answer to a phone that wants to pair.  Kept for good only once the phone got its token
        (``pair_done``); a phone that went away meanwhile is forgotten again (``pair_gone``)."""
        req = self.pending.pop(sid, None)
        if req is None or self.server is None:
            return
        if not ok:
            self.server.decide(sid, False, {"t": "denied", "why": "no", "text": "The PC said no."})
            log.info("phone link: pairing with %s refused", req["name"])
            return
        phone, token = self.phones.add(req["name"])
        self._handing[sid] = phone.id
        self.server.decide(sid, True, {"t": "paired", "device": phone.id, "token": token,
                                       "pc": self.app.saved.phone_pc_id, "pc_name": pairing.pc_name(),
                                       "port": self.port, "fp": self.identity.fingerprint})
        log.info("phone link: %s allowed - handing it its token", phone.name)

    def _pair_done(self, sid: str) -> None:
        pid = self._handing.pop(sid, None)
        if pid is None:
            return
        self.phones.trim(keep=pid)
        self.app.save()
        log.info("phone link: paired with %s", (self.phones.get(pid) or pairing.Phone(pid, "?", 0)).name)
        self.changed.emit()

    def _pair_gone(self, sid: str) -> None:
        """A phone that wanted to pair went away (or nobody answered in time): its question goes, and a token
        that never reached it is taken back."""
        self.pending.pop(sid, None)
        if self.window is not None:
            self.window.drop(sid)
        pid = self._handing.pop(sid, None)
        if pid is not None:
            self.phones.remove(pid)
            log.info("phone link: the phone went away before it got its token - not paired")
            self.changed.emit()

    def remove_phone(self, pid: str) -> None:
        self.phones.remove(pid)
        self.app.save()
        for s in list(self.sessions.values()):
            if s.phone == pid and self.server is not None:
                self.server.close(s.sid)
        self.update()
        self.changed.emit()

    def connected(self) -> list[str]:
        return sorted({s.name for s in self.sessions.values()})

    # ================================================================== events from the network
    def _on_event(self, kind: str, sid: str, msg: Any, blob: Any) -> None:
        try:
            if kind == "msg":
                s = self.sessions.get(sid)
                if s is not None:
                    self._command(s, msg, blob)
            elif kind == "open":
                self._opened(sid, msg)
            elif kind == "closed":
                self._closed(sid)
            elif kind == "pair":
                self._pair_request(sid, msg)
            elif kind == "pair_done":
                self._pair_done(sid)
            elif kind == "pair_gone":
                self._pair_gone(sid)
            elif kind == "media":
                self._send_media(msg)
        except Exception:  # noqa: BLE001 - a phone must never take the cat down
            log.exception("phone link: %s failed", kind)

    def _pair_request(self, sid: str, msg: dict[str, Any]) -> None:
        if self.server is None:
            return
        if self.window is None or not self.code.matches(msg.get("code")):
            self.server.decide(sid, False, {"t": "denied", "why": "code", "text": "That pairing code isn't valid "
                               "(any more). Open Settings → Phone → Connect a phone on the PC and scan the new code."})
            return
        self.code.new()                               # (once: the window shows a new one)
        name = pairing.clean_name(msg.get("name"))
        self.pending[sid] = {"name": name, "peer": str(msg.get("peer") or "")}
        log.info("phone link: %s (%s) wants to pair", name, msg.get("peer"))
        self.window.ask(sid, name, str(msg.get("peer") or ""))

    def _opened(self, sid: str, info: dict[str, Any]) -> None:
        s = Session(sid, str(info["phone"]), str(info["name"]))
        self.sessions[sid] = s
        self.phones.seen(s.phone)
        self.app._ensure_chat()
        self._send(s, {"t": "welcome", "pc": self.app.saved.phone_pc_id, "pc_name": pairing.pc_name(),
                       "proto": protocol.PROTOCOL, "version": __version__})
        self._send(s, self._theme_msg())
        log.info("phone link: %s connected", s.name)
        self._sync()
        self._timer.start()
        self.changed.emit()

    def _closed(self, sid: str) -> None:
        s = self.sessions.pop(sid, None)
        if s is None:
            return
        log.info("phone link: %s disconnected", s.name)
        if not self.sessions:
            self._timer.stop()
        self._media_update()
        self.changed.emit()

    # ================================================================== the chat -> the phones
    def _send(self, s: Session, msg: dict[str, Any], blob: bytes | None = None, droppable: bool = False) -> None:
        if self.server is not None:
            self.server.send(s.sid, msg, blob, droppable)

    def _all(self, msg: dict[str, Any], blob: bytes | None = None) -> None:
        for s in list(self.sessions.values()):
            self._send(s, msg, blob)

    def _sync(self) -> None:
        if not self.sessions:
            self._timer.stop()
            return
        chat = self.app.chat
        if chat is None:
            return
        rows = self._rows(chat)
        state = self._state(chat)
        for s in list(self.sessions.values()):
            diff = {k: v for k, v in state.items() if k not in s.state or s.state[k] != v}
            if diff:                                  # (first: the rows are drawn with the cat's name)
                self._send(s, {"t": "state", **diff})
                s.state.update(diff)
            same = 0
            n = min(len(rows), len(s.rows))
            while same < n and rows[same] == s.rows[same]:
                same += 1
            if same < len(rows) or len(s.rows) != len(rows):
                self._send(s, {"t": "msgs", "at": same, "rows": [list(r) for r in rows[same:]]})
                s.rows = list(rows)

    def _rows(self, chat: Any) -> list[tuple[str, str]]:
        return [("files", self._files_row(m.text)) if m.role == "files" else (m.role, m.text) for m in chat.msgs]

    def _files_row(self, text: str) -> str:
        """A files message for the phone: each file's key, name, size, folder - looked at once."""
        got = self._frows.get(text)
        if got is not None:
            return got
        try:
            data = json.loads(text)
        except ValueError:
            data = {"files": [ln for ln in text.splitlines() if ln.strip()]}
        entries = []
        for p in data.get("files") or []:
            path = Path(str(p))
            key = hashlib.sha1(str(path).lower().encode("utf-8")).hexdigest()[:16]
            mine = own_data(path)
            if not mine:
                self.file_paths[key] = str(path)
            there = path.exists() and not mine
            is_dir = there and path.is_dir()
            size = path.stat().st_size if there and not is_dir else 0
            ext = path.suffix.lower()
            entries.append({"key": key, "name": path.name, "dir": str(path.parent), "exists": there, "is_dir": is_dir,
                            "size": "folder" if is_dir else _size_text(size) if there else "gone", "bytes": size,
                            "picture": ext in _PICTURE_EXT and not is_dir, "runnable": ext in RUN_EXT})
        row = json.dumps({"files": entries, "note": str(data.get("note") or "")}, ensure_ascii=False)
        if len(self._frows) > 300:
            self._frows.clear()
        self._frows[text] = row
        return row

    def _state(self, chat: Any) -> dict[str, Any]:
        app = self.app
        ws = app.workspace
        vm = chat._vm_state
        return {
            "busy": bool(chat._busy),
            "auto": bool(app.saved.auto_mode),
            "background": bool(app.saved.background_mode),
            "workspace": {"path": ws, "name": os.path.basename(ws.rstrip("\\/")) or ws} if ws else None,
            "model": {"text": chat.model_btn.text(), "temp": bool(chat._model_temp), "tip": chat.model_btn.toolTip()},
            "usage": {"hot": bool(chat._usage_hot), "tip": chat.usage_btn.toolTip()},
            "banner": None if chat.model_bar.isHidden() else chat.model_bar.text(),
            "watches": [[int(w), str(t)] for w, t in chat._watch_items],
            "vm": None if vm is None else {"status": vm[0], "running": bool(vm[2])},
            "confirm": chat.confirm_info,
            "choice": chat.choice_info,
            "name": naming.label(),
            "talk_to": naming.talk_to(),
            "chat_id": app._chat_id,
        }

    # ------------------------------------------------------------------ the look
    def _theme_changed(self) -> None:
        self._theme = None
        if self.sessions:
            self._all(self._theme_msg())

    def _theme_msg(self) -> dict[str, Any]:
        if self._theme is None:
            s = theme.current()
            style = dataclasses.asdict(s)
            style["uses_pixel_font"] = s.uses_pixel_font
            if self._icons is None:
                self._icons = {name: _png(self.app.sprites.icon(name, 1).toImage()) for name in effects_art.ICONS}
            self._theme = {"t": "theme", "style": style, "size": theme.size_factor(), "icons": self._icons,
                           "face": _png(self.app.sprites.icon_image(50)),
                           "glyphs": {k: v for k, v in pixelfont.GLYPHS.items()},
                           "glyph": [pixelfont.GLYPH_W, pixelfont.GLYPH_H, pixelfont.ADVANCE],
                           "greeting": GREETING, "suggestions": list(SUGGESTIONS), "max_files": MAX_FILES,
                           "max_bytes": MAX_BYTES}
        return self._theme

    # ------------------------------------------------------------------ what the app tells the phones
    def notify(self, title: str, text: str) -> None:
        """A Windows notification of the cat: the phones show it too."""
        if self.sessions:
            self._all({"t": "notify", "title": title, "text": text})

    def wants_vm(self) -> bool:
        return any(s.wants_vm for s in self.sessions.values())

    def vm_frame(self, data: bytes) -> None:
        now = time.monotonic()
        for s in list(self.sessions.values()):
            if s.wants_vm and now - s.vm_t >= VM_FRAME_S:
                s.vm_t = now
                self._send(s, {"t": "vmframe"}, data, droppable=True)

    def mirror_popup(self, pop: Any, title: str, text: str, ok: str, cancel: str | None, force: bool = False) -> None:
        """A popup of the app: to the phone whose command opened it (``force``: to every phone).  Answered on
        either side, it's gone on both."""
        targets = list(self.sessions.values()) if force else [self.acting] if self.acting is not None else []
        if not targets:
            return
        self._popup_seq += 1
        pid = self._popup_seq
        self._popups[pid] = pop
        for s in targets:
            self._send(s, {"t": "popup", "id": pid, "title": title, "html": text, "ok": ok, "cancel": cancel})

        def gone(_ok: bool, i: int = pid) -> None:
            if self._popups.pop(i, None) is not None:
                self._all({"t": "popup_close", "id": i})

        pop.answered.connect(gone)

    def pick_folder(self) -> bool:
        """The workspace folder is picked on the phone (a command of it runs): True."""
        if self.acting is None:
            return False
        self._send(self.acting, {"t": "pick_folder", "start": self.app.workspace or ""})
        return True

    def draft(self, text: str) -> bool:
        if self.acting is None:
            return False
        self._send(self.acting, {"t": "draft", "text": text})
        return True

    def open_menu(self, which: str) -> bool:
        if self.acting is None:
            return False
        self._send_menu(self.acting, which, opened=True)
        return True

    # ================================================================== the phones -> the chat
    def _command(self, s: Session, msg: dict[str, Any], blob: bytes | None) -> None:
        kind = msg.get("t")
        if kind not in COMMANDS:
            log.info("phone link: %s sent an unknown command %r", s.name, kind)
            return
        if self.app.chat is None:
            self.app._ensure_chat()
        self.acting = s
        try:
            getattr(self, f"_c_{kind}")(s, msg, blob)
        except (TypeError, ValueError, KeyError) as exc:
            log.info("phone link: bad %s from %s (%s)", kind, s.name, exc)
        finally:
            self.acting = None
        if kind not in ("upload", "thumb", "get", "dirs", "ls", "music"):
            self._sync()

    def _toast(self, s: Session, text: str) -> None:
        self._send(s, {"t": "toast", "text": text})

    # ------------------------------------------------------------------ messages
    def _c_send(self, s: Session, msg: dict[str, Any], _blob: Any) -> None:
        chat = self.app.chat
        text = str(msg.get("text") or "")[:200_000]
        cmd = text.strip().lower()
        cid = msg.get("cid")
        if cmd in ("/work", "/workspace"):
            self.pick_folder()
            self._send(s, {"t": "sent", "cid": cid, "ok": True})
            return
        if cmd in SETTING_COMMANDS:
            self._send(s, {"t": "sent", "cid": cid, "ok": False, "text": "That's a setting - it can only be changed "
                                                                          "on the PC."})
            return
        if chat._busy or chat._confirm_cb is not None:  # (refused before anything is taken: the files stay)
            why = ("I'm still working - wait a moment, or press STOP." if chat._busy else "Answer my question first.")
            self._send(s, {"t": "sent", "cid": cid, "ok": False, "text": why})
            return
        files: list[Attachment] = []
        used = [str(u) for u in list(msg.get("files") or [])[:MAX_FILES]]
        for uid in used:
            up = s.uploads.get(uid)
            if up is not None and up.att is not None:
                files.append(up.att)
        for p in list(msg.get("pc_files") or [])[:MAX_FILES - len(files)]:
            path = self._in_workspace(p)
            if path is None or not path.is_file():
                continue
            try:
                files.append(read_file(path))
            except AttachError as exc:
                self._toast(s, f"😿 {exc}")
            except OSError as exc:
                self._toast(s, f"😿 I couldn't read {path.name}: {exc.strerror or exc}")
        if not chat.send_external(text, files):
            self._send(s, {"t": "sent", "cid": cid, "ok": False, "text": "Nothing to send."})
            return
        for uid in used:                                 # (sent: the phone's files are used up)
            s.uploads.pop(uid, None)
        self._send(s, {"t": "sent", "cid": cid, "ok": True})

    def _c_upload(self, s: Session, msg: dict[str, Any], blob: bytes | None) -> None:
        uid = str(msg["id"])[:40]
        up = s.uploads.get(uid)
        if up is None:
            if len(s.uploads) >= MAX_FILES * 2:
                self._send(s, {"t": "upload_error", "id": uid, "text": f"At most {MAX_FILES} files per message."})
                return
            size = int(msg.get("size") or 0)
            if size > MAX_BYTES:
                self._send(s, {"t": "upload_error", "id": uid, "text": f"{msg.get('name')} is too big - files up to "
                                                                       f"{MAX_BYTES // 1024 // 1024} MB can be added."})
                return
            name = Path(str(msg.get("name") or "file")).name[:120] or "file"
            up = s.uploads[uid] = _Upload(name, size)
        if blob:
            up.data += blob
        if len(up.data) > MAX_BYTES:
            s.uploads.pop(uid, None)
            self._send(s, {"t": "upload_error", "id": uid, "text": f"{up.name} is too big."})
            return
        if not msg.get("last"):
            return
        tmp = Path(tempfile.mkdtemp(prefix="phone-", dir=paths.cache_dir()))
        try:
            f = tmp / up.name
            f.write_bytes(bytes(up.data))
            up.att = read_file(f)
            up.data = bytearray()
            self._send(s, {"t": "uploaded", "id": uid, "label": up.att.label, "kind": up.att.kind,
                           "note": up.att.note})
        except AttachError as exc:
            s.uploads.pop(uid, None)
            self._send(s, {"t": "upload_error", "id": uid, "text": str(exc)})
        except OSError as exc:
            s.uploads.pop(uid, None)
            self._send(s, {"t": "upload_error", "id": uid, "text": f"Couldn't read {up.name}: {exc.strerror or exc}"})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _c_upload_cancel(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        s.uploads.pop(str(msg.get("id")), None)

    def _c_stop(self, s: Session, _m: Any, _b: Any) -> None:
        if self.app.chat._busy:
            self.app.chat.stop_requested.emit()

    def _c_answer(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        if not self.app.chat.answer_card(int(msg["card"]), str(msg["answer"])):
            self._toast(s, "That question isn't open any more.")

    def _c_new_chat(self, s: Session, _m: Any, _b: Any) -> None:
        self.app.chat.hide_history()
        self.app.chat.new_chat_requested.emit()

    def _c_toggle(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        what = msg.get("what")
        chat = self.app.chat
        if what == "auto":
            chat.auto_toggled.emit()
        elif what == "background":
            chat.background_toggled.emit()
        elif what == "work":
            if self.app.workspace:
                self.app.set_workspace(None)
            else:
                self.pick_folder()

    def _c_workspace(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        path = str(msg.get("path") or "")
        if not path:
            self.pick_folder()
            return
        if own_data(Path(path)):
            self._toast(s, "That folder holds Pixel Cat's own data - pick another one.")
            return
        self.app.set_workspace(path)

    def _c_watch_cancel(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        self.app.chat.watch_cancel_requested.emit(int(msg["id"]))

    # ------------------------------------------------------------------ menus
    def _phone_chat_menu(self) -> list[MenuItem]:
        src = {it.key: it for it in self.app._chat_menu_items()}
        out = []
        for key in PHONE_MENU:
            it = src.get(key)
            if it is None:
                continue
            if key == "chat:work":
                it = dc_replace(it, children=[c for c in it.children if c.key != "work:open"])
            elif key == "chat:conns":
                it = dc_replace(it, children=[dc_replace(c, children=[k for k in c.children
                                                                      if k.key.startswith(_CONN_KIDS)])
                                              for c in it.children if not c.key.startswith("conn:add:")])
            elif key == "chat:skills":
                it = dc_replace(it, children=[dc_replace(c, children=[k for k in c.children
                                                                      if k.key.startswith(_SKILL_KIDS)])
                                              for c in it.children if not c.key.startswith(("skill:add:", "skill:open"))])
            out.append(it)
        out.append(MenuItem("phone:panels", "Side panels", "music", note="MUSIC · USAGE · FILES", children=[
            MenuItem("phone:music", "Music", "music"), MenuItem("phone:usage", "Usage and context", "usage"),
            MenuItem("phone:files", "Workspace files", "folder_on")]))
        out.append(MenuItem("phone:settings", "Settings are on the PC", "gear", info=True, separator_before=True))
        return out

    def _menu_items(self, which: str) -> list[MenuItem]:
        if which == "chat":
            return self._phone_chat_menu()
        if which == "model":
            return self.app._model_menu_items()
        if which == "usage":
            self.app._copilot_quota()
            return [it for it in self.app._usage_items() if it.key != "usage:limits"]
        raise ValueError(which)

    def _send_menu(self, s: Session, which: str, opened: bool = False) -> None:
        allowed: set[str] = set()
        items = menu_json(self._menu_items(which), allowed)
        s.menus[which] = {k for k in allowed if not k.startswith("phone:") and k != "chat:history"}
        self._send(s, {"t": "menu", "which": which, "items": items, "open": opened})

    def _c_menu(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        self._send_menu(s, str(msg.get("which")))

    def _c_pick(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        which, key = str(msg.get("which")), str(msg.get("key"))
        if key not in s.menus.get(which, set()):
            log.info("phone link: %s picked %r - not in its %s menu", s.name, key, which)
            return
        if which == "chat":
            parts = key.split(":")
            if key.startswith("task:last:") and len(parts) == 3 and parts[2].isdigit():
                t = self.app.tasks.get(int(parts[2]))          # (its run's chat - here, not on the PC's screen)
                if t is not None and t.last_chat:
                    self.app.open_saved_chat(t.last_chat)
            else:
                self.app._on_chat_menu(key)
        elif which == "model":
            self.app._on_model_menu(key)
        self._send_menu(s, which)

    # ------------------------------------------------------------------ the chat history
    def _c_history(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        q = " ".join(str(msg.get("q") or "").lower().split())
        items = self.app._history_items()
        shown = [i for i in items if not q or q in i.title.lower() or q in i.find]
        self._send(s, {"t": "history", "q": q, "total": len(items), "current": self.app._chat_id,
                       "items": [{"id": i.id, "title": i.title, "updated": i.updated, "count": i.count,
                                  "model": i.model} for i in shown]})

    def _c_history_open(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        self.app.open_saved_chat(str(msg["id"]))
        self.app.chat.hide_history()

    def _c_history_delete(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        self.app._delete_saved_chat(str(msg["id"]))
        self._c_history(s, {"q": msg.get("q")}, None)

    def _c_history_delete_all(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        self.app._delete_all_chats()
        self._c_history(s, {}, None)

    # ------------------------------------------------------------------ the VM
    def _c_vm(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        if msg.get("action") in ("summary", "stop"):
            self.app._vm_action(str(msg["action"]))

    def _c_vm_watch(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        s.wants_vm = bool(msg.get("on"))
        s.vm_t = 0.0
        if s.wants_vm:
            self.app._vm_poll()

    # ------------------------------------------------------------------ music
    def _c_music_watch(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        s.music = bool(msg.get("on"))
        s.art = set()
        self._media_update()
        if s.music and self._media is not None:
            self._send_media(self._media.tracks)

    def _media_update(self) -> None:
        want = any(s.music for s in self.sessions.values())
        if want and self._media is None:
            from ..desktop.media import MediaWatcher

            self._media = MediaWatcher(lambda tracks: self._ev.event.emit("media", "", tracks, None),
                                       self.media_backend)
        if self._media is not None and self._media.active != want:
            self._media.set_active(want)

    def _send_media(self, tracks: Any) -> None:
        out = []
        arts: dict[str, bytes] = {}
        for t in tracks or []:
            art = hashlib.sha1(t.art).hexdigest()[:12] if t.art else None
            if art:
                arts[art] = t.art
            out.append({"source": t.source, "app": t.app, "title": t.title, "artist": t.artist, "album": t.album,
                        "status": t.status, "position": round(t.pos_now(), 2), "duration": t.duration,
                        "rate": t.rate, "can": sorted(t.can), "shuffle": t.shuffle, "repeat": t.repeat,
                        "current": t.current, "art": art})
        for s in list(self.sessions.values()):
            if not s.music:
                continue
            for key, data in arts.items():
                if key not in s.art:
                    s.art.add(key)
                    self._send(s, {"t": "art", "key": key}, data)
            self._send(s, {"t": "music", "tracks": out})

    def _c_music(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        from ..desktop.media import ACTIONS

        action = str(msg.get("action"))
        if self._media is not None and action in ACTIONS:
            self._media.command(str(msg.get("source") or ""), action, msg.get("value"))

    # ------------------------------------------------------------------ files: the workspace, the cards
    def _in_workspace(self, p: Any) -> Path | None:
        """A path inside this chat's workspace (or the workspace itself) - None for anything else."""
        ws = self.app.workspace
        if not ws or not isinstance(p, str) or not p:
            return None
        try:
            path = Path(p).resolve()
            root = Path(ws).resolve()
        except OSError:
            return None
        if (path == root or root in path.parents) and not own_data(path):
            return path
        return None

    def _resolve(self, msg: dict[str, Any]) -> Path | None:
        key = msg.get("key")
        if isinstance(key, str) and key in self.file_paths:
            p = Path(self.file_paths[key])
            return None if own_data(p) else p
        return self._in_workspace(msg.get("path"))

    def _c_ls(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        ws = self.app.workspace
        path = self._in_workspace(msg.get("path") or ws)
        if path is None:
            self._send(s, {"t": "ls", "path": msg.get("path"), "workspace": ws, "entries": None})
            return

        def work() -> list[dict[str, Any]]:
            out = []
            with os.scandir(path) as it:
                for e in it:
                    try:
                        is_dir = e.is_dir()
                        size = 0 if is_dir else e.stat().st_size
                    except OSError:
                        continue
                    ext = os.path.splitext(e.name)[1].lower()
                    out.append({"name": e.name, "path": e.path, "dir": is_dir, "size": "" if is_dir else
                                _size_text(size), "picture": ext in _PICTURE_EXT, "runnable": ext in RUN_EXT})
                    if len(out) >= 1000:
                        break
            out.sort(key=lambda d: (not d["dir"], d["name"].lower()))
            return out

        def done(res: Any) -> None:
            ok = not isinstance(res, Exception)
            self._send(s, {"t": "ls", "path": str(path), "workspace": ws, "entries": res if ok else [],
                           "error": "" if ok else str(res)})

        self.app._in_background(work, done)

    def _c_dirs(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        """Folders of this PC, to pick the workspace on the phone (only folders, never files)."""
        from ..llm.tools import workspace_problem

        want = str(msg.get("path") or "")

        def work() -> dict[str, Any]:
            if not want:
                roots = []
                for alias, label in (("desktop", "Desktop"), ("documents", "Documents"), ("downloads", "Downloads"),
                                     ("pictures", "Pictures"), ("music", "Music"), ("videos", "Videos")):
                    p = paths.known_folder(alias)
                    if p is not None and p.is_dir():
                        roots.append({"name": label, "path": str(p)})
                roots.append({"name": f"Your user folder ({Path.home().name})", "path": str(Path.home())})
                try:
                    roots += [{"name": d, "path": d} for d in os.listdrives()]
                except (AttributeError, OSError):
                    pass
                return {"path": "", "parent": None, "entries": roots, "ok": False, "why": ""}
            p = Path(want)
            if not p.is_absolute() or not p.is_dir() or own_data(p):
                raise OSError(f"{want} can't be opened")
            entries = []
            with os.scandir(p) as it:
                for e in it:
                    try:
                        if e.is_dir() and not _hidden(e) and not own_data(Path(e.path)):
                            entries.append({"name": e.name, "path": e.path})
                    except OSError:
                        continue
                    if len(entries) >= 500:
                        break
            entries.sort(key=lambda d: d["name"].lower())
            why = workspace_problem(p)
            parent = str(p.parent) if p.parent != p else ""
            return {"path": str(p), "parent": parent, "entries": entries, "ok": why is None, "why": why or ""}

        def done(res: Any) -> None:
            if isinstance(res, Exception):
                self._send(s, {"t": "dirs", "path": want, "error": str(res), "entries": []})
            else:
                self._send(s, {"t": "dirs", **res})

        self.app._in_background(work, done)

    def _c_get(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        req = msg.get("req")
        path = self._resolve(msg)
        if path is None or not path.is_file():
            self._send(s, {"t": "file_error", "req": req, "text": "That file isn't there (any more)."})
            return
        if path.stat().st_size > MAX_FILE:
            self._send(s, {"t": "file_error", "req": req, "text": f"{path.name} is too big for the phone."})
            return
        if self.server is not None:
            self.server.send_file(s.sid, req, path, path.name)

    def _c_thumb(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        path = self._resolve(msg)
        ref = {"key": msg.get("key")} if msg.get("key") else {"path": msg.get("path")}
        if path is None or path.suffix.lower() not in _PICTURE_EXT or not path.is_file():
            self._send(s, {"t": "thumb", **ref, "ok": False})
            return

        def work() -> bytes:
            if path.stat().st_size > 60 * 2 ** 20:
                raise OSError("too big")
            reader = QImageReader(str(path))
            reader.setAutoTransform(True)
            size = reader.size()
            if size.isValid() and not size.isEmpty():
                k = min(1.0, THUMB_SIDE / max(size.width(), size.height()))
                reader.setScaledSize(QSize(max(1, int(size.width() * k)), max(1, int(size.height() * k))))
            img = reader.read()
            if img.isNull():
                raise OSError("not a picture")
            if img.hasAlphaChannel():
                return _png_bytes(img)
            return _jpeg(img)

        def done(res: Any) -> None:
            if isinstance(res, Exception):
                self._send(s, {"t": "thumb", **ref, "ok": False})
            else:
                self._send(s, {"t": "thumb", **ref, "ok": True}, res)

        self.app._in_background(work, done)

    # ------------------------------------------------------------------ popups
    def _c_popup_answer(self, s: Session, msg: dict[str, Any], _b: Any) -> None:
        pop = self._popups.get(int(msg["id"]))
        if pop is not None:
            pop._finish(bool(msg.get("ok")))


def _png_bytes(img: QImage) -> bytes:
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba.data())
