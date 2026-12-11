"""The chat's side panels: the free space left and right of the conversation when the chat is wide (fullscreen).

* right, on top: ``MusicPanel`` - what plays on this PC, from any app (Windows' media sessions,
  desktop/media.py), with its buttons: shuffle, previous, play/pause, next, repeat and the time bar.  It only
  asks Windows while it shows; the buttons are the user's - the AI has no tool for them.
* right, below: ``UsagePanel`` - how full this chat's context is and what every AI model used against its
  limits (the usage button's list, always in view).
* left: ``FilesPanel`` - work mode's folder as a tree (it follows changes by itself): double click opens a
  file (programs are shown in their folder, never run), drag one into the message box, right click for more.
* left, on top: ``TodoPanel`` - the user's own to-do lists (todos.py): the same in every chat; a task written
  in another chat says so (a click opens that chat).  Only for the user - the AI never sees it.
"""
from __future__ import annotations

import html
import os
import time
from datetime import datetime
from typing import Any, Callable

from PySide6.QtCore import QDir, QEvent, QModelIndex, QPoint, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (QColor, QFont, QFontMetrics, QIcon, QKeyEvent, QMouseEvent, QPainter, QPainterPath,
                           QPaintEvent, QPen, QPixmap)
from PySide6.QtWidgets import (QAbstractItemView, QFileSystemModel, QFrame, QHBoxLayout, QLabel, QLineEdit, QListView,
                               QListWidget, QListWidgetItem, QMenu, QPlainTextEdit, QPushButton, QSizePolicy, QSlider,
                               QStyle, QStyledItemDelegate, QTreeView, QVBoxLayout, QWidget)

from ..desktop.media import MediaWatcher, Track, fmt_time
from ..sprites.library import SpriteLibrary
from ..todos import TodoStore
from . import theme

PRESS_QUIET_S = 0.5                  # after a button: older news from Windows is ignored this long (no flicker back)
NEXT_REPEAT = {"none": "list", "list": "track", "track": "none"}


def _elide(label: QLabel, text: str, width: int) -> None:
    label.ensurePolished()
    shown = label.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, max(12, width))
    label.setText(shown)
    label.setToolTip(text if shown != text else "")


def _label(name: str, text: str = "") -> QLabel:
    lb = QLabel(text)
    lb.setObjectName(name)
    if name == "sideTitle":                       # (a little badge - only as wide as its text)
        lb.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
    return lb


# ------------------------------------------------------------------ the cartoon look
def _round(st: Any, px: int) -> str:
    return "" if st.pixel else f"border-radius: {px}px;"


def outline(st: Any) -> QColor:
    """The cartoon outline: the style's ink - dark on light styles even where their ink is a soft grey."""
    c = QColor(st.ink)
    if QColor(st.field).lightnessF() > 0.6 and c.lightnessF() > 0.45:
        c = QColor(st.text)
    return c


def card_css(u: int, font_px: int) -> str:
    """The side panels' chunky parts: thick dark outlines, round buttons and knobs (square ones in the pixel
    styles), an accent badge as the title."""
    st = theme.current()
    ink = outline(st).name()
    small = max(9, int(font_px * 0.8))
    font = "'Consolas'" if st.uses_pixel_font else "'Segoe UI'"
    b, s, big = 2 * u, 16 * u, 22 * u
    return f"""
    QLabel#sideTitle {{ background: {st.accent}; color: {st.on_accent}; border: {b}px solid {ink};
        {_round(st, 6 * u)} font-family: {font}; font-weight: bold; font-size: {small}px; padding: {u}px {4 * u}px; }}
    QPushButton#sideChip {{ background: {st.paper_dark}; color: {st.text}; border: {b}px solid {ink};
        {_round(st, 6 * u)} font-family: 'Segoe UI'; font-weight: bold; font-size: {small}px; padding: {u}px {3 * u}px; }}
    QPushButton#sideChip:hover {{ background: {st.accent}; color: {st.on_accent}; }}
    QPushButton#mediaBtn {{ background: {st.paper}; border: {b}px solid {ink}; {_round(st, s // 2)} padding: 0;
        min-width: {s - 2 * b}px; max-width: {s - 2 * b}px; min-height: {s - 2 * b}px; max-height: {s - 2 * b}px; }}
    QPushButton#mediaBtn:hover {{ background: {st.paper_dark}; }}
    QPushButton#mediaBtn:pressed {{ background: {st.accent}; }}
    QPushButton#mediaBtn:disabled {{ background: {st.field}; border-color: {st.paper_dark}; }}
    QPushButton#playBtn {{ background: {st.accent}; border: {b}px solid {ink}; {_round(st, big // 2)} padding: 0;
        min-width: {big - 2 * b}px; max-width: {big - 2 * b}px; min-height: {big - 2 * b}px; max-height: {big - 2 * b}px; }}
    QPushButton#playBtn:hover {{ background: {st.accent_dark}; }}
    QPushButton#playBtn:disabled {{ background: {st.paper_dark}; border-color: {st.paper_dark}; }}
    QSlider {{ min-height: {12 * u}px; }}
    QSlider::groove:horizontal {{ height: {3 * u}px; background: {st.paper}; border: {u}px solid {ink};
        {_round(st, 2 * u)} }}
    QSlider::sub-page:horizontal {{ background: {st.accent}; border: {u}px solid {ink}; {_round(st, 2 * u)} }}
    QSlider::handle:horizontal {{ background: {st.paper}; border: {b}px solid {ink}; width: {6 * u}px;
        margin: -{3 * u}px 0; {_round(st, 5 * u)} }}
    QSlider::handle:horizontal:hover {{ background: {st.accent}; }}
    QSlider::handle:horizontal:disabled {{ background: {st.paper_dark}; border-color: {st.paper_dark}; }}
    QListWidget#todoList {{ background: transparent; border: none; outline: 0; }}
    QFrame#todoDetail {{ background: {st.paper}; border: {b}px solid {ink}; {_round(st, 6 * u)} }}
    QLineEdit#todoAdd, QLineEdit#todoTitle, QLineEdit#todoName {{ background: {st.paper}; color: {st.text};
        border: {b}px solid {ink}; {_round(st, 6 * u)} font-family: 'Segoe UI', 'Segoe UI Emoji'; font-size: {font_px}px;
        padding: {u}px {3 * u}px; selection-background-color: {st.accent}; selection-color: {st.on_accent}; }}
    QLineEdit#todoAdd:focus, QLineEdit#todoTitle:focus, QLineEdit#todoName:focus {{ border-color: {st.accent_dark}; }}
    QLineEdit#todoTitle {{ font-weight: bold; }}
    QPlainTextEdit#todoNote {{ background: {st.field}; color: {st.text}; border: {b}px solid {ink}; {_round(st, 5 * u)}
        font-family: 'Segoe UI', 'Segoe UI Emoji'; font-size: {max(9, int(font_px * 0.9))}px; padding: {u}px;
        selection-background-color: {st.accent}; selection-color: {st.on_accent}; }}
    QPlainTextEdit#todoNote:focus {{ border-color: {st.accent_dark}; }}
    QPushButton#todoDanger {{ background: {st.paper}; color: {st.text}; border: {b}px solid {ink}; {_round(st, 6 * u)}
        font-family: 'Segoe UI'; font-weight: bold; font-size: {small}px; padding: {u}px {3 * u}px; }}
    QPushButton#todoDanger:hover {{ background: #ff6b6b; color: white; }}
    """


class _Card(QFrame):
    """A side panel's card: the field colour, a thick dark outline and a hard comic shadow (notched corners in
    the pixel styles, rounded ones otherwise)."""

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("sideCard")
        self.u = 2

    def _pad(self, u: int) -> tuple[int, int, int, int]:
        """The layout's margins: room for the outline and the shadow."""
        return 2 * u + 4 * u, 2 * u + 3 * u, 2 * u + 3 * u + 4 * u, 2 * u + 3 * u + 4 * u

    def paintEvent(self, _e: QPaintEvent) -> None:  # noqa: N802
        st = theme.current()
        u = self.u
        bw, sh = 2 * u, 3 * u
        r = self.rect().adjusted(0, 0, -sh, -sh)
        ink, fill = outline(st), QColor(st.field)
        p = QPainter(self)
        if st.pixel:
            def notched(rect: QRect, c: QColor, k: int) -> None:
                p.fillRect(rect.x() + k, rect.y(), rect.width() - 2 * k, rect.height(), c)
                p.fillRect(rect.x(), rect.y() + k, rect.width(), rect.height() - 2 * k, c)
            notched(r.translated(sh, sh), ink, bw)
            notched(r, ink, bw)
            notched(r.adjusted(bw, bw, -bw, -bw), fill, bw)
        else:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rad = max(4.0, st.radius * u / 2 + 3 * u)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(ink)
            p.drawRoundedRect(QRectF(r.translated(sh, sh)), rad, rad)
            p.setPen(QPen(ink, bw))
            p.setBrush(fill)
            p.drawRoundedRect(QRectF(r).adjusted(bw / 2, bw / 2, -bw / 2, -bw / 2), rad, rad)
        p.end()


# ------------------------------------------------------------------ music
class _Seek(QSlider):
    """The time bar: a click jumps there (and can be dragged on from there)."""

    def mousePressEvent(self, e: QMouseEvent) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton and self.maximum() > self.minimum() and self.isEnabled():
            v = QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), int(e.position().x()), self.width())
            self.setValue(v)
        super().mousePressEvent(e)


class MusicPanel(_Card):
    _arrived = Signal(object)                     # the watcher's tracks (sent from its thread)

    _TIPS = {"shuffle": "Shuffle", "previous": "Previous track", "toggle": "Play / pause", "next": "Next track",
             "repeat": "Repeat: off / all / this track"}

    def __init__(self, sprites: SpriteLibrary) -> None:
        super().__init__()
        self.sprites = sprites
        self.font_px = 13
        self.backend: Any = None                  # (tests: a stand-in for Windows' media sessions)
        self.watcher: MediaWatcher | None = None
        self.tracks: list[Track] = []
        self.source: str | None = None            # the app the user picked (None: the one Windows shows)
        self._dragging = False
        self._pressed = 0.0
        self._art_key: tuple | None = None
        self._arrived.connect(self._got)
        self._tick = QTimer(self)
        self._tick.setInterval(500)
        self._tick.timeout.connect(self._show_time)

        self.title = _label("sideTitle", "NOW PLAYING")
        self.app_btn = QPushButton()
        self.app_btn.setObjectName("sideChip")
        self.app_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.app_btn.clicked.connect(self._next_source)
        self.art = _label("songArt")
        self.art.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.song = _label("songTitle")
        self.artist = _label("songSub")
        self.album = _label("songSub")
        self.pos_lbl = _label("songSub", "0:00")
        self.dur_lbl = _label("songSub", "0:00")
        self.seek = _Seek(Qt.Orientation.Horizontal)
        self.seek.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.seek.sliderPressed.connect(self._seek_start)
        self.seek.sliderMoved.connect(lambda v: self.pos_lbl.setText(fmt_time(v)))
        self.seek.sliderReleased.connect(self._seek_end)
        self.btns: dict[str, QPushButton] = {}
        for name in ("shuffle", "previous", "toggle", "next", "repeat"):
            b = QPushButton()
            b.setObjectName("playBtn" if name == "toggle" else "mediaBtn")
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setToolTip(self._TIPS[name])
            b.clicked.connect(lambda _c=False, n=name: self._press(n))
            self.btns[name] = b
        self.empty = _label("sideText", "Nothing's playing right now. Play music in any app - Spotify, YouTube in "
                                        "your browser, Media Player... - and you can control it from here.")
        self.empty.setWordWrap(True)

        self._v = QVBoxLayout(self)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.addWidget(self.title)
        head.addStretch(1)
        head.addWidget(self.app_btn)
        self._v.addLayout(head)
        self.body = QWidget()
        bv = QVBoxLayout(self.body)
        bv.setContentsMargins(0, 0, 0, 0)
        self._bv = bv
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.art, 0, Qt.AlignmentFlag.AlignTop)
        texts = QVBoxLayout()
        texts.setContentsMargins(0, 0, 0, 0)
        texts.setSpacing(0)
        for w in (self.song, self.artist, self.album):
            texts.addWidget(w)
        texts.addStretch(1)
        row.addLayout(texts, 1)
        self._row = row
        bv.addLayout(row)
        seek = QHBoxLayout()
        seek.setContentsMargins(0, 0, 0, 0)
        seek.addWidget(self.pos_lbl)
        seek.addWidget(self.seek, 1)
        seek.addWidget(self.dur_lbl)
        bv.addLayout(seek)
        ctl = QHBoxLayout()
        ctl.setContentsMargins(0, 0, 0, 0)
        ctl.addStretch(1)
        for b in self.btns.values():
            ctl.addWidget(b, 0, Qt.AlignmentFlag.AlignVCenter)
        ctl.addStretch(1)
        self._ctl = ctl
        bv.addLayout(ctl)
        self._v.addWidget(self.body)
        self._v.addWidget(self.empty)
        self.apply_scale(2)

    # -- looks ----------------------------------------------------------------------------------------
    def apply_scale(self, u: int, font_px: int | None = None) -> None:
        self.u = u
        self.font_px = font_px or self.font_px
        self.setStyleSheet(card_css(u, self.font_px))
        self._v.setContentsMargins(*self._pad(u))
        self._v.setSpacing(3 * u)
        self._bv.setSpacing(3 * u)
        self._row.setSpacing(5 * u)
        self._ctl.setSpacing(3 * u)
        self._art_key = None
        self._fit_art()
        for name, b in self.btns.items():
            b.setIconSize(self.sprites.icon("play", u + 1 if name == "toggle" else u).size())
        self._render()

    def _fit_art(self) -> None:
        """The cover grows with the panel (a third of it, within limits)."""
        u = self.u
        side = max(30 * u, min(48 * u, int(self.width() * 0.3)))
        if self.art.width() != side:
            self.art.setFixedSize(side, side)
            self._art_key = None

    @property
    def track(self) -> Track | None:
        if not self.tracks:
            return None
        if self.source:
            for t in self.tracks:
                if t.source == self.source:
                    return t
        return self.tracks[0]

    def set_watching(self, on: bool) -> None:
        """Ask Windows once a second (only while the panel shows - minimized or small, it doesn't)."""
        if on and self.watcher is None:
            self.watcher = MediaWatcher(self._arrived.emit, self.backend)
        if self.watcher is not None and self.watcher.active != on:
            self.watcher.set_active(on)
        if on:
            self._render()
        else:
            self._tick.stop()

    def _got(self, tracks: list[Track]) -> None:
        if time.monotonic() - self._pressed < PRESS_QUIET_S:
            return                                # (from before the button's effect - the next one is right)
        self.tracks = list(tracks)
        self._render()

    def _render(self) -> None:
        t = self.track
        self.body.setVisible(t is not None)
        self.app_btn.setVisible(t is not None)
        self.empty.setVisible(t is None)
        if t is None:
            self._tick.stop()
            return
        u = self.u
        many = len(self.tracks) > 1
        self.app_btn.setText(t.app + (" ▸" if many else ""))
        self.app_btn.setToolTip(f"Playing in {t.app}" + (" - click for the next app that plays something" if many
                                                         else ""))
        width = max(40, self.width() - sum(self._pad(u)[::2]) - self.art.width() - 5 * u)
        _elide(self.song, t.title or "(no title)", width)
        _elide(self.artist, t.artist, width)
        self.artist.setVisible(bool(t.artist))
        _elide(self.album, t.album, width)
        self.album.setVisible(bool(t.album) and t.album != t.title)
        key = (t.key, self.art.width(), bool(t.art))
        if key != self._art_key:
            self._art_key = key
            self.art.setPixmap(self._cover(t))
        can_seek = "seek" in t.can and t.duration > 0
        self.seek.setEnabled(can_seek)
        self.seek.setRange(0, max(1, int(t.duration)))
        self.dur_lbl.setText(fmt_time(t.duration) if t.duration else "LIVE")
        self._show_time()
        self.btns["toggle"].setIcon(QIcon(self.sprites.icon("pause" if t.playing else "play", u + 1)))
        self.btns["toggle"].setEnabled(bool({"play", "pause"} & t.can) or t.playing)
        self.btns["previous"].setIcon(QIcon(self.sprites.icon("prev", u)))
        self.btns["previous"].setEnabled("previous" in t.can)
        self.btns["next"].setIcon(QIcon(self.sprites.icon("next", u)))
        self.btns["next"].setEnabled("next" in t.can)
        self.btns["shuffle"].setVisible(t.shuffle is not None)
        self.btns["shuffle"].setIcon(QIcon(self.sprites.icon("shuffle_on" if t.shuffle else "shuffle_off", u)))
        self.btns["shuffle"].setEnabled("shuffle" in t.can)
        self.btns["repeat"].setVisible(t.repeat is not None)
        self.btns["repeat"].setIcon(QIcon(self.sprites.icon({"list": "repeat_on", "track": "repeat_one"}.get(
            t.repeat or "", "repeat_off"), u)))
        self.btns["repeat"].setEnabled("repeat" in t.can)
        if t.playing and self.isVisible():
            self._tick.start()
        else:
            self._tick.stop()

    def _cover(self, t: Track) -> QPixmap:
        """The cover in a frame: a thick dark outline, rounded (square in the pixel styles)."""
        st = theme.current()
        side, u = self.art.width(), self.u
        bw = 2 * u
        src = QPixmap()
        if t.art and src.loadFromData(t.art):
            src = src.scaled(side, side, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                             Qt.TransformationMode.SmoothTransformation)
            src = src.copy((src.width() - side) // 2, (src.height() - side) // 2, side, side)
        else:
            icon = self.sprites.icon("music", max(1, side // 18))
            src = QPixmap(side, side)
            src.fill(QColor(st.paper_dark))
            p = QPainter(src)
            p.drawPixmap((side - icon.width()) // 2, (side - icon.height()) // 2, icon)
            p.end()
        out = QPixmap(side, side)
        out.fill(Qt.GlobalColor.transparent)
        p = QPainter(out)
        rect = QRectF(bw / 2, bw / 2, side - bw, side - bw)
        if st.pixel:
            p.drawPixmap(0, 0, src)
            p.fillRect(0, 0, side, bw, outline(st))
            p.fillRect(0, side - bw, side, bw, outline(st))
            p.fillRect(0, 0, bw, side, outline(st))
            p.fillRect(side - bw, 0, bw, side, outline(st))
        else:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rad = 5.0 * u
            path = QPainterPath()
            path.addRoundedRect(rect, rad, rad)
            p.setClipPath(path)
            p.drawPixmap(0, 0, src)
            p.setClipping(False)
            p.setPen(QPen(outline(st), bw))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(rect, rad, rad)
        p.end()
        return out

    def _show_time(self) -> None:
        t = self.track
        if t is None or self._dragging:
            return
        pos = t.pos_now()
        self.pos_lbl.setText(fmt_time(pos))
        self.seek.blockSignals(True)
        self.seek.setValue(int(pos))
        self.seek.blockSignals(False)

    # -- the buttons ----------------------------------------------------------------------------------
    def _seek_start(self) -> None:
        self._dragging = True

    def _seek_end(self) -> None:
        self._dragging = False
        self._press("seek", self.seek.value())

    def _press(self, action: str, value: Any = None) -> None:
        t = self.track
        if t is None or self.watcher is None:
            return
        now = time.monotonic()
        if action == "toggle":
            pos = t.pos_now(now)
            t.status, t.position, t.at = ("paused" if t.playing else "playing"), pos, now
        elif action == "seek":
            t.position, t.at = float(value), now
        elif action == "shuffle":
            value = not bool(t.shuffle)
            t.shuffle = value
        elif action == "repeat":
            value = NEXT_REPEAT.get(t.repeat or "none", "list")
            t.repeat = value
        self._pressed = now
        self.watcher.command(t.source, action, value)
        self._render()

    def _next_source(self) -> None:
        if len(self.tracks) < 2:
            return
        cur = self.track
        i = next((k for k, t in enumerate(self.tracks) if cur is not None and t.source == cur.source), 0)
        self.source = self.tracks[(i + 1) % len(self.tracks)].source
        self._art_key = None
        self._render()

    def resizeEvent(self, e) -> None:  # type: ignore[no-untyped-def]  # noqa: N802
        super().resizeEvent(e)
        self._fit_art()
        self._render()

    def hideEvent(self, e) -> None:  # type: ignore[no-untyped-def]  # noqa: N802
        super().hideEvent(e)
        self._tick.stop()


# ------------------------------------------------------------------ usage and context
class _UsageRows(QWidget):
    """The usage list's rows: a line (with its note on the right) and, where there is one, a bar."""

    clicked = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.items: list[Any] = []                # menu.MenuItem: key, label, note, bar, info, separator_before
        self.u = 2
        self.font_px = 13
        self._rects: list[tuple[Any, QRect]] = []
        self._hover = ""
        self.setMouseTracking(True)

    def apply_scale(self, u: int, font_px: int) -> None:
        self.u, self.font_px = u, font_px
        self._relayout()

    def set_items(self, items: list[Any]) -> None:
        self.items = list(items)
        self._relayout()

    def _fonts(self) -> tuple[QFont, QFont]:
        f = QFont("Segoe UI")
        f.setPixelSize(max(9, int(self.font_px * 0.9)))
        s = QFont("Segoe UI")
        s.setPixelSize(max(8, int(self.font_px * 0.75)))
        return f, s

    def _relayout(self) -> None:
        f, _s = self._fonts()
        line = QFontMetrics(f).height() + self.u
        y = 0
        self._rects = []
        for it in self.items:
            if it.separator_before and self._rects:
                y += 5 * self.u
            h = line + (7 * self.u if it.bar is not None else 0)
            self._rects.append((it, QRect(0, y, 10_000, h)))
            y += h + self.u
        self.setFixedHeight(max(1, y))
        self.update()

    def paintEvent(self, _e: QPaintEvent) -> None:  # noqa: N802
        st = theme.current()
        u, w = self.u, self.width()
        f, s = self._fonts()
        fm, sm = QFontMetrics(f), QFontMetrics(s)
        p = QPainter(self)
        for i, (it, r) in enumerate(self._rects):
            if it.separator_before and i:
                p.fillRect(0, r.y() - 3 * u, w, u, QColor(st.paper_dark))
            note = str(it.note or "")
            nw = sm.horizontalAdvance(note) + 2 * u if note else 0
            link = not it.info
            color = QColor(st.accent_dark if link else st.text)
            p.setPen(color)
            label = fm.elidedText(str(it.label), Qt.TextElideMode.ElideRight, max(20, w - nw))
            f.setBold(link)
            f.setUnderline(link and self._hover == it.key)
            p.setFont(f)
            p.drawText(0, r.y() + fm.ascent(), label)
            if note:
                p.setFont(s)
                p.setPen(QColor(st.muted))
                p.drawText(w - nw + 2 * u, r.y() + fm.ascent(), note)
            if it.bar is not None:
                frac = max(0.0, min(1.0, float(it.bar)))
                fill = QColor(255, 80, 80) if frac >= 0.95 else QColor(255, 159, 67) if frac >= 0.8 else \
                    QColor(st.accent)
                self._bar(p, QRect(0, r.y() + fm.height() + u, w - u, 5 * u), frac, fill, st)
        p.end()

    def _bar(self, p: QPainter, r: QRect, frac: float, fill: QColor, st: Any) -> None:
        """A chunky bar: a dark outline, the empty part light, the used part in colour."""
        u = self.u
        ink, empty = outline(st), QColor(st.paper)
        if st.pixel:
            p.fillRect(r, ink)
            inner = r.adjusted(u, u, -u, -u)
            p.fillRect(inner, empty)
            if frac > 0:
                p.fillRect(inner.x(), inner.y(), max(u, int(inner.width() * frac)), inner.height(), fill)
            return
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rf = QRectF(r).adjusted(u / 2, u / 2, -u / 2, -u / 2)
        rad = rf.height() / 2
        path = QPainterPath()
        path.addRoundedRect(rf, rad, rad)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(empty)
        p.drawPath(path)
        if frac > 0:
            p.setClipPath(path)
            p.fillRect(QRectF(rf.x(), rf.y(), max(rf.height(), rf.width() * frac), rf.height()), fill)
            p.setClipping(False)
        p.setPen(QPen(ink, u))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)
        p.restore()

    def _at(self, pos: QPoint) -> Any:
        for it, r in self._rects:
            if r.contains(pos) and not it.info:
                return it
        return None

    def mouseMoveEvent(self, e: QMouseEvent) -> None:  # noqa: N802
        it = self._at(e.position().toPoint())
        key = it.key if it is not None else ""
        if key != self._hover:
            self._hover = key
            self.setCursor(Qt.CursorShape.PointingHandCursor if key else Qt.CursorShape.ArrowCursor)
            self.update()

    def leaveEvent(self, e) -> None:  # type: ignore[no-untyped-def]  # noqa: N802
        super().leaveEvent(e)
        if self._hover:
            self._hover = ""
            self.update()

    def mousePressEvent(self, e: QMouseEvent) -> None:  # noqa: N802
        it = self._at(e.position().toPoint())
        if it is not None and e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(it.key)


class UsagePanel(_Card):
    clicked = Signal(str)                         # a row that does something ("Limits and sign-in…")

    def __init__(self) -> None:
        super().__init__()
        self.title = _label("sideTitle", "USAGE AND CONTEXT")
        self.rows = _UsageRows()
        self.rows.clicked.connect(self.clicked.emit)
        self._v = QVBoxLayout(self)
        self._v.addWidget(self.title, 0, Qt.AlignmentFlag.AlignLeft)
        self._v.addWidget(self.rows)

    def apply_scale(self, u: int, font_px: int) -> None:
        self.u = u
        self.setStyleSheet(card_css(u, font_px))
        self._v.setContentsMargins(*self._pad(u))
        self._v.setSpacing(4 * u)
        self.rows.apply_scale(u, font_px)

    def set_items(self, items: list[Any]) -> None:
        self.rows.set_items(items)


# ------------------------------------------------------------------ work mode's files
class FilesPanel(_Card):
    path_action = Signal(str, str)                # (open | show | copy | attach | copy_path | folder, the path)
    choose_folder = Signal()                      # work mode is off: the user wants to pick a folder

    def __init__(self, sprites: SpriteLibrary) -> None:
        super().__init__()
        self.sprites = sprites
        self.folder: str | None = None
        self.model: QFileSystemModel | None = None
        self.title = _label("sideTitle", "WORKSPACE")
        self.open_lbl = _label("sideText", '<a href="folder">Open folder</a>')
        self.open_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.open_lbl.linkActivated.connect(lambda _l: self.folder and self.path_action.emit("folder", self.folder))
        self.name = _label("songTitle")
        self.tree = QTreeView()
        self.tree.setHeaderHidden(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setAnimated(False)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.setDragEnabled(True)
        self.tree.setDragDropMode(QAbstractItemView.DragDropMode.DragOnly)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        self.tree.doubleClicked.connect(self._open)
        self.tree.setToolTip("Double click: open · drag a file into the message box to attach it · right click: more")
        self.hint = _label("sideText", "")
        self.hint.setWordWrap(True)
        self.hint.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.hint.linkActivated.connect(lambda _l: self.choose_folder.emit())
        self._v = QVBoxLayout(self)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.addWidget(self.title)
        head.addStretch(1)
        head.addWidget(self.open_lbl)
        self._v.addLayout(head)
        self._v.addWidget(self.name)
        self._v.addWidget(self.tree, 1)
        self._v.addWidget(self.hint)
        self.set_folder(None)

    def apply_scale(self, u: int, font_px: int = 13) -> None:
        self.u = u
        self.setStyleSheet(card_css(u, font_px))
        self._v.setContentsMargins(*self._pad(u))
        self._v.setSpacing(3 * u)
        self.tree.setIndentation(8 * u)
        st = theme.current()
        self.hint.setText(self._hint_html(st))
        self.open_lbl.setText(f'<a href="folder" style="color:{st.accent}">Open folder</a>')
        if self.folder:
            self._show_name()

    @staticmethod
    def _hint_html(st: Any) -> str:
        return ("Work mode is off. Give this chat a folder and its files show up here - I work freely in it. "
                f'<a href="choose" style="color:{st.accent}">Choose a folder…</a>')

    def set_folder(self, folder: str | None) -> None:
        """Work mode's folder (None: work mode is off - a hint instead)."""
        folder = folder if folder and os.path.isdir(folder) else None
        if folder == self.folder and (folder is None or self.model is not None):
            return
        self.folder = folder
        if self.model is not None:
            self.tree.setModel(None)
            self.model.deleteLater()                  # (its watchers on the old folder stop)
            self.model = None
        if folder:
            m = QFileSystemModel(self)
            m.setReadOnly(True)
            m.setFilter(QDir.Filter.AllEntries | QDir.Filter.NoDotAndDotDot | QDir.Filter.AllDirs)
            root = m.setRootPath(folder)
            self.tree.setModel(m)
            self.tree.setRootIndex(root)
            for col in range(1, m.columnCount()):
                self.tree.hideColumn(col)
            self.model = m
            self._show_name()
        for w in (self.name, self.tree, self.open_lbl):
            w.setVisible(bool(folder))
        self.hint.setText(self._hint_html(theme.current()))
        self.hint.setVisible(not folder)

    def _show_name(self) -> None:
        name = os.path.basename((self.folder or "").rstrip("\\/")) or (self.folder or "")
        _elide(self.name, f"📁 {name}", max(40, self.width() - 10 * self.width() // 100))
        self.name.setToolTip(self.folder or "")

    def resizeEvent(self, e) -> None:  # type: ignore[no-untyped-def]  # noqa: N802
        super().resizeEvent(e)
        if self.folder:
            self._show_name()

    def path_at(self, index: QModelIndex) -> tuple[str, bool]:
        if self.model is None or not index.isValid():
            return "", False
        return self.model.filePath(index), self.model.isDir(index)

    def actions_for(self, path: str, is_dir: bool) -> list[tuple[str, str]]:
        """The right click's choices: (label, action)."""
        out = [] if is_dir else [("Open", "open")]
        out.append(("Show in folder", "show"))
        if not is_dir:
            out.append(("Add to my message", "attach"))
        out += [("Copy", "copy"), ("Copy path", "copy_path")]
        return out

    def _open(self, index: QModelIndex) -> None:
        path, is_dir = self.path_at(index)
        if path and not is_dir:
            self.path_action.emit("open", path)

    def _menu(self, pos: QPoint) -> None:
        path, is_dir = self.path_at(self.tree.indexAt(pos))
        if not path:
            return
        menu = QMenu(self)
        menu.setStyleSheet(theme.tray_menu_stylesheet())
        for label, action in self.actions_for(path, is_dir):
            menu.addAction(label, lambda a=action, p=path: self.path_action.emit(a, p))
        menu.exec(self.tree.viewport().mapToGlobal(pos))


# ------------------------------------------------------------------ the user's own to-do list
ROLE_ID = Qt.ItemDataRole.UserRole


def _when(t: float) -> str:
    if not t:
        return ""
    d = datetime.fromtimestamp(t)
    now = datetime.now()
    if d.date() == now.date():
        return f"today {d:%H:%M}"
    return f"{d:%d %b} {d:%H:%M}" if d.year == now.year else f"{d:%d %b %Y}"


class _TodoDelegate(QStyledItemDelegate):
    """A task's row: a chunky checkbox, its text (wrapped; struck through when done) and below it - when there
    is one - a pill saying which chat it came from (a click opens that chat) and the start of its note."""

    def __init__(self, panel: "TodoPanel", view: QListWidget) -> None:
        super().__init__(view)
        self.panel, self.view = panel, view

    def _fonts(self) -> tuple[QFont, QFont]:
        fp = self.panel.font_px
        f = QFont("Segoe UI")
        f.setPixelSize(max(9, int(fp * 0.95)))
        s = QFont("Segoe UI")
        s.setPixelSize(max(8, int(fp * 0.78)))
        return f, s

    def geometry(self, rect: QRect, it: dict[str, Any]) -> dict[str, QRect]:
        """Where a row's parts are: check, text, and sub (the line below) / tag (the pill in it)."""
        u = self.panel.u
        f, s = self._fonts()
        fm, sm = QFontMetrics(f), QFontMetrics(s)
        box = 8 * u
        x0 = rect.x() + 3 * u
        check = QRect(x0, rect.y() + 3 * u + max(0, (fm.height() - box) // 2), box, box)
        tx = x0 + box + 4 * u
        tw = max(20, rect.x() + rect.width() - tx - 3 * u)
        th = fm.boundingRect(QRect(0, 0, tw, 100_000), int(Qt.TextFlag.TextWordWrap), it["text"]).height()
        out = {"check": check, "text": QRect(tx, rect.y() + 3 * u, tw, max(th, fm.height()))}
        tag = self.panel.tag_of(it)
        if tag is not None or it["note"].strip():
            y = out["text"].y() + out["text"].height() + u
            out["sub"] = QRect(tx, y, tw, sm.height() + 2 * u)
            if tag is not None:
                out["tag"] = QRect(tx, y, min(tw, sm.horizontalAdvance(tag[0]) + 7 * u), sm.height() + 2 * u)
        return out

    def sizeHint(self, option, index) -> QSize:  # type: ignore[no-untyped-def]  # noqa: N802
        it = self.panel.item_of(index)
        w = max(60, self.view.width() - 2 * self.view.frameWidth())
        if it is None:
            return QSize(w, 10)
        g = self.geometry(QRect(0, 0, w, 0), it)
        return QSize(w, max(r.y() + r.height() for r in g.values()) + 3 * self.panel.u)

    def paint(self, p: QPainter, option, index) -> None:  # type: ignore[no-untyped-def]
        it = self.panel.item_of(index)
        if it is None:
            return
        st = theme.current()
        u = self.panel.u
        r = option.rect
        g = self.geometry(r, it)
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, not st.pixel)
        sel = bool(option.state & QStyle.StateFlag.State_Selected)
        hov = bool(option.state & QStyle.StateFlag.State_MouseOver)
        if sel or hov:
            bg = QColor(st.accent)
            bg.setAlpha(70 if sel else 28)
            rr = QRectF(r.adjusted(u, u // 2, -u, -u // 2))
            if st.pixel:
                p.fillRect(rr, bg)
            else:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(bg)
                p.drawRoundedRect(rr, 4 * u, 4 * u)
        self._check(p, g["check"], it["done"], st, u)
        f, s = self._fonts()
        f.setStrikeOut(it["done"])
        p.setFont(f)
        p.setPen(QColor(st.muted if it["done"] else st.text))
        p.drawText(g["text"], int(Qt.TextFlag.TextWordWrap), it["text"])
        if "sub" in g:
            p.setFont(s)
            sm = QFontMetrics(s)
            x = g["sub"].x()
            tag = self.panel.tag_of(it)
            if tag is not None:
                tr = QRectF(g["tag"]).adjusted(u / 2, u / 2, -u / 2, -u / 2)
                link = bool(tag[1])
                fill = QColor(st.accent if link else st.paper_dark)
                if not link or not hov:
                    fill.setAlpha(110 if link else 255)
                p.setPen(QPen(outline(st), max(1, u)))
                p.setBrush(fill)
                if st.pixel:
                    p.drawRect(tr)
                else:
                    p.drawRoundedRect(tr, tr.height() / 2, tr.height() / 2)
                p.setPen(QColor(st.text))
                p.drawText(g["tag"].adjusted(3 * u, 0, -2 * u, 0),
                           int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                           sm.elidedText(tag[0], Qt.TextElideMode.ElideRight, g["tag"].width() - 5 * u))
                x = g["tag"].x() + g["tag"].width() + 3 * u
            note = it["note"].strip()
            if note:
                room = g["sub"].x() + g["sub"].width() - x
                if room > 20:
                    p.setPen(QColor(st.muted))
                    first = " ".join(note.splitlines()[0].split())
                    p.drawText(QRect(x, g["sub"].y(), room, g["sub"].height()),
                               int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                               sm.elidedText("📝 " + first, Qt.TextElideMode.ElideRight, room))
        p.restore()

    @staticmethod
    def _check(p: QPainter, r: QRect, done: bool, st: Any, u: int) -> None:
        ink = outline(st)
        fill = QColor(st.accent if done else st.paper)
        if st.pixel:
            p.fillRect(r, ink)
            p.fillRect(r.adjusted(u, u, -u, -u), fill)
        else:
            p.setPen(QPen(ink, 1.5 * u))
            p.setBrush(fill)
            p.drawRoundedRect(QRectF(r).adjusted(0.75 * u, 0.75 * u, -0.75 * u, -0.75 * u), 2.5 * u, 2.5 * u)
        if done:
            w, h = r.width(), r.height()
            path = QPainterPath()
            path.moveTo(r.x() + 0.24 * w, r.y() + 0.52 * h)
            path.lineTo(r.x() + 0.43 * w, r.y() + 0.72 * h)
            path.lineTo(r.x() + 0.78 * w, r.y() + 0.3 * h)
            pen = QPen(QColor(st.on_accent), 1.6 * u)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(path)

    def editorEvent(self, event, model, option, index) -> bool:  # type: ignore[no-untyped-def]  # noqa: N802
        """A click on the box ticks the task off; on the pill it opens the chat the task came from."""
        if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            it = self.panel.item_of(index)
            if it is not None:
                g = self.geometry(option.rect, it)
                pos = event.position().toPoint()
                u = self.panel.u
                if g["check"].adjusted(-2 * u, -2 * u, 2 * u, 2 * u).contains(pos):
                    QTimer.singleShot(0, lambda i=it["id"], d=not it["done"]: self.panel.set_done(i, d))
                    return True
                tag = self.panel.tag_of(it)
                if "tag" in g and g["tag"].contains(pos) and tag is not None and tag[1]:
                    QTimer.singleShot(0, lambda c=tag[1]: self.panel.open_chat.emit(c))
                    return True
        return super().editorEvent(event, model, option, index)


class TodoPanel(_Card):
    """The user's own to-do lists - the same in every chat (``TodoStore``).  A list chip to switch, add, rename
    or delete lists; a field to add tasks; tasks to tick off, drag into order, open (title, notes, where it was
    written) and delete (with undo); the done ones below.  It folds up to its title."""

    open_chat = Signal(str)                       # a task's "from another chat" pill: open that chat
    collapsed_changed = Signal(bool)

    def __init__(self, sprites: SpriteLibrary) -> None:
        super().__init__()
        self.sprites = sprites
        self.font_px = 13
        self.store: TodoStore | None = None
        self.chat_key: Callable[[], str] = lambda: ""     # this chat's id (made if it has none yet)
        self.chat_id = ""                         # the open chat's id
        self.titles: dict[str, str] = {}          # chat id -> its title (the chat history)
        self._items: dict[str, dict[str, Any]] = {}
        self._sel = ""                            # the selected task (its details show)
        self._detail_id = ""                      # ...the one the details were filled for
        self._rebuilding = False
        self._renaming = ""                       # the list whose name is being typed ("": none)
        self._folded: bool | None = None
        self._note_timer = QTimer(self)
        self._note_timer.setSingleShot(True)
        self._note_timer.setInterval(500)
        self._note_timer.timeout.connect(self._commit_note)
        self._undo_timer = QTimer(self)
        self._undo_timer.setSingleShot(True)
        self._undo_timer.setInterval(8000)
        self._undo_timer.timeout.connect(lambda: self.undo_lbl.hide())

        self.title = _label("sideTitle", "TO-DO")
        self.count = _label("sideText")
        self.list_btn = QPushButton()
        self.list_btn.setObjectName("sideChip")
        self.list_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list_btn.setToolTip("Your lists: switch, add a new one, rename, delete")
        self.list_btn.clicked.connect(self._list_menu)
        self.name_edit = QLineEdit()
        self.name_edit.setObjectName("todoName")
        self.name_edit.setPlaceholderText("List name")
        self.name_edit.setMaxLength(60)
        self.name_edit.returnPressed.connect(self._name_done)
        self.name_edit.installEventFilter(self)
        self.name_edit.hide()
        self.fold_btn = QPushButton()
        self.fold_btn.setObjectName("mediaBtn")
        self.fold_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.fold_btn.clicked.connect(lambda: self.store and self.store.set_flag("collapsed",
                                                                                 not self.store.data["collapsed"]))
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.addWidget(self.title)
        head.addWidget(self.count)
        head.addStretch(1)
        head.addWidget(self.list_btn)
        head.addWidget(self.name_edit, 1)
        head.addWidget(self.fold_btn)
        self._head = head

        self.body = QWidget()
        bv = QVBoxLayout(self.body)
        bv.setContentsMargins(0, 0, 0, 0)
        self._bv = bv
        self.add_edit = QLineEdit()
        self.add_edit.setObjectName("todoAdd")
        self.add_edit.setPlaceholderText("Add a task… (Enter)")
        self.add_edit.setMaxLength(500)
        self.add_edit.returnPressed.connect(self._add)
        self.add_btn = QPushButton()
        self.add_btn.setObjectName("mediaBtn")
        self.add_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.add_btn.setToolTip("Add the task")
        self.add_btn.clicked.connect(self._add)
        add = QHBoxLayout()
        add.setContentsMargins(0, 0, 0, 0)
        add.addWidget(self.add_edit, 1)
        add.addWidget(self.add_btn)
        self._add_row = add
        bv.addLayout(add)
        self.open_list = self._make_list(drag=True)
        bv.addWidget(self.open_list, 3)
        self.empty = _label("sideText", "Nothing to do here - add a task above. 🎉")
        self.empty.setWordWrap(True)
        bv.addWidget(self.empty)
        self.done_head = _label("sideText")
        self.done_head.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.done_head.linkActivated.connect(self._done_link)
        bv.addWidget(self.done_head)
        self.done_list = self._make_list(drag=False)
        bv.addWidget(self.done_list, 1)
        self.undo_lbl = _label("sideText")
        self.undo_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.undo_lbl.linkActivated.connect(lambda _l: self.undo())
        self.undo_lbl.hide()
        bv.addWidget(self.undo_lbl)

        self.detail = QFrame()
        self.detail.setObjectName("todoDetail")
        dv = QVBoxLayout(self.detail)
        self._dv = dv
        self.d_title = QLineEdit()
        self.d_title.setObjectName("todoTitle")
        self.d_title.setMaxLength(500)
        self.d_title.editingFinished.connect(self._commit_title)
        self.d_note = QPlainTextEdit()
        self.d_note.setObjectName("todoNote")
        self.d_note.setPlaceholderText("Notes… (anything you want to remember for this task)")
        self.d_note.textChanged.connect(self._note_timer.start)
        self.d_meta = _label("sideText")
        self.d_meta.setWordWrap(True)
        self.d_meta.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.d_meta.linkActivated.connect(lambda cid: self.open_chat.emit(cid))
        self.d_done = QPushButton()
        self.d_done.setObjectName("sideChip")
        self.d_done.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.d_done.clicked.connect(lambda: self._sel and self.set_done(self._sel, not self._items[self._sel]["done"]))
        self.d_delete = QPushButton("Delete")
        self.d_delete.setObjectName("todoDanger")
        self.d_delete.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.d_delete.clicked.connect(lambda: self._sel and self.delete(self._sel))
        self.d_close = QPushButton("Close")
        self.d_close.setObjectName("sideChip")
        self.d_close.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.d_close.clicked.connect(self.close_detail)
        btns = QHBoxLayout()
        btns.setContentsMargins(0, 0, 0, 0)
        btns.addWidget(self.d_done)
        btns.addStretch(1)
        btns.addWidget(self.d_delete)
        btns.addWidget(self.d_close)
        self._d_btns = btns
        dv.addWidget(self.d_title)
        dv.addWidget(self.d_note, 1)
        dv.addWidget(self.d_meta)
        dv.addLayout(btns)
        self.detail.hide()
        bv.addWidget(self.detail, 1)
        bv.addStretch(0)
        self._bv_stretch = bv.count() - 1

        self._v = QVBoxLayout(self)
        self._v.addLayout(head)
        self._v.addWidget(self.body, 1)
        self.apply_scale(2)

    # -- looks ----------------------------------------------------------------------------------------
    def apply_scale(self, u: int, font_px: int | None = None) -> None:
        self.u = u
        self.font_px = font_px or self.font_px
        self.setStyleSheet(card_css(u, self.font_px))
        self._v.setContentsMargins(*self._pad(u))
        self._v.setSpacing(3 * u)
        self._bv.setSpacing(3 * u)
        self._dv.setContentsMargins(4 * u, 4 * u, 4 * u, 4 * u)
        self._dv.setSpacing(3 * u)
        self._head.setSpacing(3 * u)
        self._add_row.setSpacing(3 * u)
        self._d_btns.setSpacing(3 * u)
        self.add_btn.setIcon(QIcon(self.sprites.icon("plus", u)))
        self.add_btn.setIconSize(self.sprites.icon("plus", u).size())
        self.d_note.setMinimumHeight(22 * u)
        self.d_note.setMaximumHeight(80 * u)
        self.refresh()

    def bind(self, store: TodoStore, chat_key: Callable[[], str]) -> None:
        """The lists to show (the app's one store - the same in every chat)."""
        if self.store is not None:
            self.store.changed.disconnect(self.refresh)
        self.store, self.chat_key = store, chat_key
        store.changed.connect(self.refresh)
        self.refresh()

    def set_chat(self, chat_id: str, titles: dict[str, str]) -> None:
        """The open chat (and the saved chats' titles): tasks from any other chat say where they came from."""
        self.chat_id, self.titles = chat_id or "", dict(titles)
        self.refresh()

    @property
    def collapsed(self) -> bool:
        return bool(self.store and self.store.data["collapsed"])

    # -- what the rows need -------------------------------------------------------------------------------
    def item_of(self, index: QModelIndex) -> dict[str, Any] | None:
        return self._items.get(index.data(ROLE_ID)) if index.isValid() else None

    def tag_of(self, it: dict[str, Any]) -> tuple[str, str] | None:
        """A task written in another chat: (the pill's text, that chat's id - "" when it isn't in the history)."""
        cid = it.get("chat") or ""
        if not cid or cid == self.chat_id:
            return None
        title = self.titles.get(cid)
        return (f"↪ from “{title}”", cid) if title else ("↪ from another chat", "")

    # -- showing it ---------------------------------------------------------------------------------------
    def _make_list(self, drag: bool) -> QListWidget:
        lw = QListWidget()
        lw.setObjectName("todoList")
        lw.setItemDelegate(_TodoDelegate(self, lw))
        lw.setMouseTracking(True)
        lw.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        lw.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        lw.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        lw.setResizeMode(QListView.ResizeMode.Adjust)
        lw.setUniformItemSizes(False)
        lw.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        lw.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        lw.customContextMenuRequested.connect(lambda pos, w=lw: self._item_menu(w, pos))
        lw.itemSelectionChanged.connect(lambda w=lw: self._selected(w))
        lw.itemDoubleClicked.connect(lambda _i: self.edit_title())
        lw.installEventFilter(self)
        if drag:
            lw.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
            lw.setDefaultDropAction(Qt.DropAction.MoveAction)
            lw.model().rowsMoved.connect(lambda *_a: self._moved())
        return lw

    def refresh(self) -> None:
        s = self.store
        if s is None:
            return
        self._rebuilding = True
        try:
            lst = s.current
            opened, done = s.open_items(lst), s.done_items(lst)
            self._items = {i["id"]: i for i in opened + done}
            if self._sel not in self._items:
                self._sel = ""
            self._fill(self.open_list, opened, True)
            self._fill(self.done_list, done, False)
            self.count.setText(f"{len(opened)} open" if opened else "all done" if done else "")
            name = QFontMetrics(self.list_btn.font()).elidedText(lst["name"], Qt.TextElideMode.ElideRight, 22 * self.u
                                                                 + self.font_px * 6)
            self.list_btn.setText(f"{name} ▾")
            show_done = bool(s.data["show_done"])
            st = theme.current()
            self.done_head.setText(
                f"✔ Done ({len(done)}) · <a href=\"toggle\" style=\"color:{st.accent_dark}\">"
                f"{'Hide' if show_done else 'Show'}</a> · <a href=\"clear\" style=\"color:{st.accent_dark}\">"
                "Clear</a>")
            self.done_head.setVisible(bool(done))
            self.done_list.setVisible(bool(done) and show_done)
            self.open_list.setVisible(bool(opened))
            self.empty.setVisible(not opened)
            folded = bool(s.data["collapsed"])
            if folded != self._folded:
                self._folded = folded
                self.body.setVisible(not folded)
                self.collapsed_changed.emit(folded)
            self.fold_btn.setIcon(QIcon(self.sprites.icon("arrow" if folded else "arrow_down", self.u)))
            self.fold_btn.setToolTip("Open the to-do list" if folded else "Fold the to-do list up")
            self._show_detail()
            self._fit_lists()
        finally:
            self._rebuilding = False

    def _fit_lists(self) -> None:
        """Each list only as tall as its tasks (more: it scrolls) - the room left stays empty at the bottom."""
        u = self.u
        for lw in (self.open_list, self.done_list):
            d = lw.itemDelegate()
            w = max(60, lw.width() - 2 * lw.frameWidth())
            h = 0
            for k in range(lw.count()):
                it = self._items.get(lw.item(k).data(ROLE_ID))
                if it is not None and isinstance(d, _TodoDelegate):
                    g = d.geometry(QRect(0, 0, w, 0), it)
                    h += max(r.y() + r.height() for r in g.values()) + 3 * u
            full = max(4, h + 2 * lw.frameWidth() + 2)
            lw.setMaximumHeight(full)
            lw.setMinimumHeight(min(full, (110 if lw is self.open_list else 45) * u))   # (the notes give way first)
        self._bv.setStretch(self._bv_stretch, 1)

    def resizeEvent(self, e) -> None:  # type: ignore[no-untyped-def]  # noqa: N802
        super().resizeEvent(e)
        QTimer.singleShot(0, self._fit_lists)          # (wrapped tasks: other heights at another width)

    def _fill(self, lw: QListWidget, items: list[dict[str, Any]], drag: bool) -> None:
        bar = lw.verticalScrollBar().value()
        ids = [i["id"] for i in items]
        lw.blockSignals(True)
        try:
            if ids != [lw.item(k).data(ROLE_ID) for k in range(lw.count())]:
                lw.clear()
                for it in items:
                    li = QListWidgetItem(it["text"])
                    li.setData(ROLE_ID, it["id"])
                    flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                    li.setFlags(flags | Qt.ItemFlag.ItemIsDragEnabled if drag else flags)
                    lw.addItem(li)
            for k in range(lw.count()):
                li = lw.item(k)
                li.setText(self._items[li.data(ROLE_ID)]["text"])
                li.setSelected(li.data(ROLE_ID) == self._sel)
        finally:
            lw.blockSignals(False)
        lw.doItemsLayout()
        lw.viewport().update()
        lw.verticalScrollBar().setValue(bar)

    def _show_detail(self) -> None:
        it = self._items.get(self._sel)
        self.detail.setVisible(it is not None)
        if it is None:
            self._detail_id = ""
            return
        fresh = self._detail_id != it["id"]
        self._detail_id = it["id"]
        if fresh or not self.d_title.hasFocus():
            self.d_title.setText(it["text"])
        if (fresh or not self.d_note.hasFocus()) and self.d_note.toPlainText() != it["note"]:
            self.d_note.blockSignals(True)
            self.d_note.setPlainText(it["note"])
            self.d_note.blockSignals(False)
        self.d_done.setText("↺ Not done yet" if it["done"] else "✔ Done")
        st = theme.current()
        cid = it.get("chat") or ""
        if not cid:
            where = ""
        elif cid == self.chat_id:
            where = " in this chat"
        elif cid in self.titles:
            where = (f' in <a href="{html.escape(cid)}" style="color:{st.accent_dark}">'
                     f'“{html.escape(self.titles[cid])}”</a>')
        else:
            where = " in another chat"
        when = _when(it["created"])
        parts = [f"Written {when}{where}" if when or where else ""]
        if it["done"] and it["done_at"]:
            parts.append(f"done {_when(it['done_at'])}")
        self.d_meta.setText(" · ".join(p for p in parts if p))

    # -- doing things -------------------------------------------------------------------------------------
    def _add(self) -> None:
        text = self.add_edit.text().strip()
        if not text or self.store is None:
            return
        cid = self.chat_key() or ""
        if cid:
            self.chat_id = cid                    # (a new chat got its id just now)
        it = self.store.add(text, cid)
        if it is None:
            return
        self.add_edit.clear()
        self.open_list.scrollToBottom()

    def set_done(self, iid: str, done: bool) -> None:
        if self.store is not None:
            self.store.set_done(iid, done)

    def delete(self, iid: str) -> None:
        it = self._items.get(iid)
        if it is None or self.store is None:
            return
        if iid == self._sel:
            self._note_timer.stop()
            self._sel = ""
        self.store.delete(iid)
        st = theme.current()
        text = it["text"] if len(it["text"]) <= 40 else it["text"][:39] + "…"
        self.undo_lbl.setText(f"🗑 Deleted “{html.escape(text)}” · <a href=\"undo\" style=\"color:{st.accent_dark}\">"
                              "Undo</a>")
        self.undo_lbl.show()
        self._undo_timer.start()

    def undo(self) -> None:
        if self.store is not None and self.store.undo():
            self.undo_lbl.hide()

    def edit_title(self) -> None:
        if self._sel:
            self.d_title.setFocus()
            self.d_title.selectAll()

    def close_detail(self) -> None:
        self._commit_note()
        self._sel = ""
        for lw in (self.open_list, self.done_list):
            lw.clearSelection()
        self._show_detail()

    def _selected(self, lw: QListWidget) -> None:
        if self._rebuilding:
            return
        self._commit_note()
        picked = lw.selectedItems()
        if picked:
            self._sel = str(picked[0].data(ROLE_ID))
            other = self.done_list if lw is self.open_list else self.open_list
            other.blockSignals(True)
            other.clearSelection()
            other.blockSignals(False)
        elif not (self.open_list.selectedItems() or self.done_list.selectedItems()):
            self._sel = ""
        self._show_detail()

    def _commit_note(self) -> None:
        self._note_timer.stop()
        if self._detail_id and self.store is not None and self._detail_id in self._items:
            self.store.update(self._detail_id, note=self.d_note.toPlainText())

    def _commit_title(self) -> None:
        if not self._detail_id or self.store is None or self._detail_id not in self._items:
            return
        text = self.d_title.text().strip()
        if text:
            self.store.update(self._detail_id, text=text)
        else:
            self.d_title.setText(self._items[self._detail_id]["text"])

    def _moved(self) -> None:
        if self._rebuilding or self.store is None:
            return
        self.store.reorder([str(self.open_list.item(k).data(ROLE_ID)) for k in range(self.open_list.count())])

    def _done_link(self, link: str) -> None:
        if self.store is None:
            return
        if link == "toggle":
            self.store.set_flag("show_done", not self.store.data["show_done"])
        elif link == "clear":
            self.store.clear_done()

    # -- lists --------------------------------------------------------------------------------------------
    def list_actions(self) -> list[tuple[str, str, Any]]:
        """The list chip's menu: (label, action, value) - action select | new | rename | clear | delete."""
        s = self.store
        if s is None:
            return []
        cur = s.current
        out: list[tuple[str, str, Any]] = []
        for lst in s.lists:
            n = sum(1 for i in lst["items"] if not i["done"])
            out.append((("● " if lst is cur else "    ") + lst["name"] + (f"  ({n})" if n else ""), "select", lst["id"]))
        out += [("New list…", "new", None), (f"Rename “{cur['name']}”…", "rename", cur["id"])]
        done = sum(1 for i in cur["items"] if i["done"])
        if done:
            out.append((f"Clear the done tasks ({done})", "clear", cur["id"]))
        n = len(cur["items"])
        what = (f"Yes, delete “{cur['name']}”" + (f" and its {n} task{'s' if n != 1 else ''}" if n else "")
                if len(s.lists) > 1 else f"Yes, empty “{cur['name']}” ({n} task{'s' if n != 1 else ''})")
        if len(s.lists) > 1 or n:
            out.append((what, "delete", cur["id"]))
        return out

    def list_action(self, action: str, value: Any = None) -> None:
        s = self.store
        if s is None:
            return
        if action == "select":
            self._commit_note()
            self._sel = ""
            s.select(str(value))
        elif action == "new":
            lst = s.add_list("New list")
            if lst is not None:
                self._rename(lst["id"])
        elif action == "rename":
            self._rename(str(value))
        elif action == "clear":
            s.clear_done(str(value))
        elif action == "delete":
            self._sel = ""
            s.delete_list(str(value))

    def _list_menu(self) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(theme.tray_menu_stylesheet())
        for label, action, value in self.list_actions():
            if action == "new":
                menu.addSeparator()
            if action == "delete":
                sub = menu.addMenu("Delete this list" if len(self.store.lists) > 1 else "Empty this list")  # type: ignore[union-attr]
                sub.setStyleSheet(theme.tray_menu_stylesheet())
                sub.addAction(label, lambda a=action, v=value: self.list_action(a, v))
                continue
            menu.addAction(label, lambda a=action, v=value: self.list_action(a, v))
        menu.exec(self.list_btn.mapToGlobal(QPoint(0, self.list_btn.height())))

    def _rename(self, lid: str) -> None:
        lst = self.store.list(lid) if self.store is not None else None
        if lst is None:
            return
        self._renaming = lid
        self.list_btn.hide()
        self.name_edit.setText(lst["name"])
        self.name_edit.show()
        self.name_edit.setFocus()
        self.name_edit.selectAll()

    def _name_done(self, keep: bool = True) -> None:
        lid, self._renaming = self._renaming, ""
        if not lid:
            return
        self.name_edit.hide()
        self.list_btn.show()
        if keep and self.store is not None:
            self.store.rename_list(lid, self.name_edit.text())

    # -- tasks: the right click and the keyboard ---------------------------------------------------------
    def item_actions(self, iid: str) -> list[tuple[str, str, Any]]:
        """A task's right-click menu: (label, action, value)."""
        it = self._items.get(iid)
        if it is None or self.store is None:
            return []
        out: list[tuple[str, str, Any]] = [("↺ Not done yet" if it["done"] else "✔ Done", "done", not it["done"]),
                                           ("Open (title and notes)", "open", None)]
        for lst in self.store.lists:
            if lst is not self.store.current:
                out.append((f"Move to “{lst['name']}”", "move", lst["id"]))
        tag = self.tag_of(it)
        if tag is not None and tag[1]:
            out.append(("Open the chat it's from", "chat", tag[1]))
        out.append(("Delete", "delete", None))
        return out

    def item_action(self, iid: str, action: str, value: Any = None) -> None:
        if self.store is None:
            return
        if action == "done":
            self.set_done(iid, bool(value))
        elif action == "open":
            self._sel = iid
            self.refresh()
            self.edit_title()
        elif action == "move":
            self.store.move_to(iid, str(value))
        elif action == "chat":
            self.open_chat.emit(str(value))
        elif action == "delete":
            self.delete(iid)

    def _item_menu(self, lw: QListWidget, pos: QPoint) -> None:
        li = lw.itemAt(pos)
        if li is None:
            return
        iid = str(li.data(ROLE_ID))
        menu = QMenu(self)
        menu.setStyleSheet(theme.tray_menu_stylesheet())
        for label, action, value in self.item_actions(iid):
            if action == "delete":
                menu.addSeparator()
            menu.addAction(label, lambda a=action, v=value: self.item_action(iid, a, v))
        menu.exec(lw.viewport().mapToGlobal(pos))

    def eventFilter(self, obj, e) -> bool:  # type: ignore[no-untyped-def]  # noqa: N802
        if e.type() == QEvent.Type.KeyPress and isinstance(e, QKeyEvent):
            if obj is self.name_edit and e.key() == Qt.Key.Key_Escape:
                self._name_done(keep=False)
                return True
            if obj in (self.open_list, self.done_list) and self._sel:
                if e.key() == Qt.Key.Key_Delete:
                    self.delete(self._sel)
                    return True
                if e.key() == Qt.Key.Key_Space:
                    self.set_done(self._sel, not self._items[self._sel]["done"])
                    return True
        elif e.type() == QEvent.Type.FocusOut and obj is self.name_edit and self._renaming:
            self._name_done()
        elif (e.type() == QEvent.Type.Resize and obj in (self.open_list, self.done_list)
              and e.size().width() != e.oldSize().width()):
            QTimer.singleShot(0, self._fit_lists)      # (another width: wrapped tasks need another height)
        return super().eventFilter(obj, e)
