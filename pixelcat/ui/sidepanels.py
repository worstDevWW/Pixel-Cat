"""The chat's side panels: the free space left and right of the conversation when the chat is wide (fullscreen).

* right, on top: ``MusicPanel`` - what plays on this PC, from any app (Windows' media sessions,
  desktop/media.py), with its buttons: shuffle, previous, play/pause, next, repeat and the time bar.  It only
  asks Windows while it shows; the buttons are the user's - the AI has no tool for them.
* right, below: ``UsagePanel`` - how full this chat's context is and what every AI model used against its
  limits (the usage button's list, always in view).
* left: ``FilesPanel`` - work mode's folder as a tree (it follows changes by itself): double click opens a
  file (programs are shown in their folder, never run), drag one into the message box, right click for more.
"""
from __future__ import annotations

import os
import time
from typing import Any

from PySide6.QtCore import QDir, QModelIndex, QPoint, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (QColor, QFont, QFontMetrics, QIcon, QMouseEvent, QPainter, QPainterPath, QPaintEvent, QPen,
                           QPixmap)
from PySide6.QtWidgets import (QAbstractItemView, QFileSystemModel, QFrame, QHBoxLayout, QLabel, QMenu, QPushButton,
                               QSizePolicy, QSlider, QStyle, QTreeView, QVBoxLayout, QWidget)

from ..desktop.media import MediaWatcher, Track, fmt_time
from ..sprites.library import SpriteLibrary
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
