"""The chat's background (Settings -> Chat background): pictures behind the messages.

Thirty of them are drawn in code (no image files - like everything of the cat), three for each style
(``STYLE_ARTS``: the menu shows them grouped by style - the first one is the style's own), painted in
the colours of their style - or, for the style that is on, in its colours as set (its accent colour
too).  "Style's own" picks the style's first one; "none" is the plain chat.  The user can add
pictures of their own: a copy (at most ``MAX_SIDE`` pixels) is kept in ``%APPDATA%\\PixelCat\\backgrounds``
and shown behind a veil of the chat's colour, so the text stays readable.  The art stays calm in the
middle, where the messages are.
"""
from __future__ import annotations

import hashlib
import math
import random
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterator

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QConicalGradient, QFont, QImage, QImageReader, QLinearGradient, QPainter,
                           QPainterPath, QPen, QPixmap, QRadialGradient)

from .. import paths
from . import theme

STRENGTHS = {"soft": 0.65, "normal": 1.0, "strong": 1.5}
VEILS = {"soft": 0.84, "normal": 0.7, "strong": 0.5}   # own pictures: how much of the chat's colour lies over them
MAX_SIDE = 2560                                         # own pictures are kept at most this big
MAX_PIXELS = 80_000_000                                 # ...and bigger ones (in pixels) are refused
MAX_OWN = 12                                            # the newest this many own pictures are kept
PICTURE_FILTER = "Pictures (*.png *.jpg *.jpeg *.bmp *.gif *.webp)"


class BackdropError(Exception):
    """Shown to the user."""


# ---------------------------------------------------------------- colours
def _mix(a: QColor, b: QColor, t: float) -> QColor:
    t = max(0.0, min(1.0, t))
    return QColor(round(a.red() + (b.red() - a.red()) * t), round(a.green() + (b.green() - a.green()) * t),
                  round(a.blue() + (b.blue() - a.blue()) * t))


@dataclass(frozen=True)
class _Pal:
    """The style's colours, mixed into the chat's own: ``pal(colour, t)`` = t of the way from the chat's
    background to ``colour`` (times the strength)."""
    st: theme.Style
    k: float

    @property
    def base(self) -> QColor:
        return QColor(self.st.field)

    @property
    def dark(self) -> bool:
        return self.base.lightnessF() < 0.45

    def __call__(self, colour: str | QColor, t: float, alpha: int = 255) -> QColor:
        c = _mix(self.base, QColor(colour), min(0.95, t * self.k))
        c.setAlpha(alpha)
        return c


def _scatter(w: float, h: float, cell: float, seed: int,
             chance: Callable[[float], float]) -> Iterator[tuple[float, float, random.Random]]:
    """Spots spread over the picture, one chance per cell - more of them near the edges (``chance`` gets
    0 in the middle .. 1 at the edge).  The same cells always get the same spots."""
    for iy in range(int(h // cell) + 1):
        for ix in range(int(w // cell) + 1):
            r = random.Random(seed * 1_000_003 + ix * 7919 + iy * 104_729)
            x, y = (ix + 0.15 + 0.7 * r.random()) * cell, (iy + 0.15 + 0.7 * r.random()) * cell
            if x > w + cell * 0.3 or y > h + cell * 0.3:
                continue
            edge = max(abs(x - w / 2) / max(1.0, w / 2), abs(y - h / 2) / max(1.0, h / 2))
            if r.random() < chance(min(1.0, edge)):
                yield x, y, r


def _wash(p: QPainter, w: float, h: float, top: QColor, bottom: QColor) -> None:
    g = QLinearGradient(0, 0, 0, h)
    g.setColorAt(0, top)
    g.setColorAt(1, bottom)
    p.fillRect(QRectF(0, 0, w, h), g)


def _wave(w: float, h: float, y: float, amp: float, length: float, phase: float,
          harmonic: float = 0.35) -> tuple[QPainterPath, QPainterPath]:
    """A wavy band down to the bottom: (the filled band, its top edge)."""
    edge = QPainterPath()
    steps = max(8, int(w / 5))
    for i in range(steps + 1):
        x = w * i / steps
        a = 2 * math.pi * x / length + phase
        yy = y + amp * (math.sin(a) + harmonic * math.sin(2 * a + phase * 1.3))
        if i == 0:
            edge.moveTo(x, yy)
        else:
            edge.lineTo(x, yy)
    band = QPainterPath(edge)
    band.lineTo(w, h + 2)
    band.lineTo(0, h + 2)
    band.closeSubpath()
    return band, edge


def _stroke(p: QPainter, path: QPainterPath, colour: QColor, width: float) -> None:
    pen = QPen(colour, width)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.strokePath(path, pen)


def _leaf(length: float, width: float = 0.32) -> QPainterPath:
    """An almond leaf from (0, 0) along +x."""
    leaf = QPainterPath()
    leaf.moveTo(0, 0)
    leaf.quadTo(length * 0.5, -length * width, length, 0)
    leaf.quadTo(length * 0.5, length * width, 0, 0)
    return leaf


def _vine(p: QPainter, pts: tuple[tuple[float, float], ...], leaves: int, size: float, stem: QColor,
          greens: tuple[QColor, QColor], rib: QColor, seed: int, width: float = 0.32, round_leaves: bool = False) -> None:
    """A stem (a curve through ``pts``: start, two controls, end) with leaves on both sides."""
    path = QPainterPath(QPointF(*pts[0]))
    path.cubicTo(QPointF(*pts[1]), QPointF(*pts[2]), QPointF(*pts[3]))
    _stroke(p, path, stem, max(1.2, size * 0.09))
    r = random.Random(seed)
    for i in range(leaves):
        t = 0.12 + 0.86 * (i + 0.5) / leaves
        pt = path.pointAtPercent(t)
        ang = -path.angleAtPercent(t)
        side = 1 if i % 2 else -1
        ln = size * (0.75 + 0.4 * r.random()) * (1.05 - 0.35 * t)
        p.save()
        p.translate(pt)
        p.rotate(ang + side * (48 + 14 * r.random()))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(greens[i % 2])
        if round_leaves:
            p.drawEllipse(QRectF(ln * 0.15, -ln * 0.33, ln * 0.75, ln * 0.66))
        else:
            p.drawPath(_leaf(ln, width))
            _stroke(p, _line(ln * 0.08, 0, ln * 0.82, 0), rib, max(0.8, ln * 0.035))
        p.restore()
    tip = path.pointAtPercent(1.0)
    p.save()
    p.translate(tip)
    p.rotate(-path.angleAtPercent(1.0))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(greens[0])
    if round_leaves:
        p.drawEllipse(QRectF(0, -size * 0.25, size * 0.6, size * 0.5))
    else:
        p.drawPath(_leaf(size * 0.7, width))
    p.restore()


def _line(x1: float, y1: float, x2: float, y2: float) -> QPainterPath:
    path = QPainterPath(QPointF(x1, y1))
    path.lineTo(x2, y2)
    return path


# ---------------------------------------------------------------- the pictures
def _paws(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    _wash(p, w, h, c(st.paper_dark, 0.0), c(st.paper_dark, 0.45))

    def paw(x: float, y: float, size: float, angle: float, col: QColor) -> None:
        p.save()
        p.translate(x, y)
        p.rotate(angle)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        pad = QPainterPath(QPointF(0, 0.02 * size))
        pad.cubicTo(0.22 * size, 0.0, 0.36 * size, 0.28 * size, 0.28 * size, 0.42 * size)
        pad.cubicTo(0.2 * size, 0.54 * size, -0.2 * size, 0.54 * size, -0.28 * size, 0.42 * size)
        pad.cubicTo(-0.36 * size, 0.28 * size, -0.22 * size, 0.0, 0, 0.02 * size)
        p.drawPath(pad)
        for tx, ty, rot in ((-0.37, -0.12, -28), (-0.14, -0.33, -9), (0.14, -0.33, 9), (0.37, -0.12, 28)):
            p.save()
            p.translate(tx * size, ty * size)
            p.rotate(rot)
            p.drawEllipse(QRectF(-0.1 * size, -0.14 * size, 0.2 * size, 0.28 * size))
            p.restore()
        p.restore()

    for x, y, r in _scatter(w, h, 66 * s, 1, lambda e: 0.12 + 0.85 * e ** 1.6):
        paw(x, y, (16 + 14 * r.random()) * s, r.uniform(-38, 38), c(st.accent, 0.26 + 0.2 * r.random()))


def _waves(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    g = QRadialGradient(QPointF(w * 0.1, h * 0.05), max(w, h) * 0.55)
    g.setColorAt(0, c(st.link, 0.07))
    g.setColorAt(1, c(st.link, 0.0))
    p.fillRect(QRectF(0, 0, w, h), g)
    for y0, t, amp, ln, ph in ((0.70, 0.09, 13, 430, 0.4), (0.79, 0.14, 11, 350, 2.0), (0.88, 0.21, 9, 290, 3.4)):
        band, edge = _wave(w, h, max(h * y0, h - (1 - y0) * 420 * s), amp * s, ln * s, ph)
        p.fillPath(band, c(st.link, t))
        _stroke(p, edge, c(st.link, t * 0.45), 1.4 * s)
    _band, edge = _wave(w, h, h * 0.2, 7 * s, 520 * s, 1.2)
    _stroke(p, edge, c(st.link, 0.07), 1.2 * s)


def _glass(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    light = "#ffffff" if c.dark else st.ink
    slant = h * 0.55
    span = w + slant
    for pos, width, t in ((0.12, 0.09, 0.04), (0.24, 0.025, 0.06), (0.55, 0.14, 0.03), (0.72, 0.03, 0.055),
                          (0.9, 0.07, 0.035)):
        x, bw = pos * span, width * span
        band = QPainterPath(QPointF(x, 0))
        band.lineTo(x + bw, 0)
        band.lineTo(x + bw - slant, h)
        band.lineTo(x - slant, h)
        band.closeSubpath()
        p.fillPath(band, c(light, t))
    g = QRadialGradient(QPointF(w / 2, h / 2), math.hypot(w, h) * 0.6)
    g.setColorAt(0.55, QColor(0, 0, 0, 0))
    g.setColorAt(1, QColor(0, 0, 0, 70 if c.dark else 18))
    p.fillRect(QRectF(0, 0, w, h), g)
    _stroke(p, _line(0, 1.5, w, 1.5), c(light, 0.08), 1.5)


def _sparkle(p: QPainter, x: float, y: float, r: float, col: QColor) -> None:
    star = QPainterPath(QPointF(x, y - r))
    star.quadTo(x, y, x + r, y)
    star.quadTo(x, y, x, y + r)
    star.quadTo(x, y, x - r, y)
    star.quadTo(x, y, x, y - r)
    p.fillPath(star, col)


def _clouds(w: float, h: float, base: float, s: float, seed: int) -> QPainterPath:
    path = QPainterPath()
    path.setFillRule(Qt.FillRule.WindingFill)
    r = random.Random(seed)
    x = -20 * s
    while x < w + 30 * s:
        rad = (16 + 14 * r.random()) * s
        path.addEllipse(QPointF(x, base + r.uniform(-4, 6) * s), rad, rad * 0.8)
        x += (22 + 14 * r.random()) * s
    path.addRect(QRectF(-30 * s, base, w + 60 * s, h - base + 2))
    return path


def _night(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    _wash(p, w, h, c(st.ink, 0.35), c(st.paper_dark, 0.6))
    for x, y, r in _scatter(w, h * 0.78, 44 * s, 7, lambda e: 0.5):
        if r.random() < 0.28:
            _sparkle(p, x, y, (2.5 + 3 * r.random()) * s, c(st.text, 0.5 + 0.35 * r.random()))
        else:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(c(st.text, 0.25 + 0.35 * r.random()))
            rad = (0.7 + 1.1 * r.random()) * s
            p.drawEllipse(QPointF(x, y), rad, rad)
    mx, my, mr = w - 46 * s, 46 * s, 17 * s
    glow = QRadialGradient(QPointF(mx, my), mr * 3.2)
    glow.setColorAt(0, c(st.text, 0.22, 200))
    glow.setColorAt(1, c(st.text, 0.0, 0))
    p.fillRect(QRectF(mx - mr * 3.2, my - mr * 3.2, mr * 6.4, mr * 6.4), glow)
    moon = QPainterPath()
    moon.addEllipse(QPointF(mx, my), mr, mr)
    bite = QPainterPath()
    bite.addEllipse(QPointF(mx + mr * 0.48, my - mr * 0.3), mr * 0.9, mr * 0.9)
    p.fillPath(moon.subtracted(bite), c(st.text, 0.92))
    p.fillPath(_clouds(w, h, h - 40 * s, s, 3), c(st.muted, 0.2))
    p.fillPath(_clouds(w, h, h - 20 * s, s, 4), c(st.muted, 0.3))
    dark = c(st.ink, 0.55)
    _vine(p, ((w + 4 * s, h + 4 * s), (w - 20 * s, h - 40 * s), (w - 30 * s, h - 60 * s), (w - 26 * s, h - 92 * s)),
          5, 24 * s, dark, (dark, c(st.ink, 0.45)), dark, 11)
    _vine(p, ((w - 40 * s, h + 4 * s), (w - 52 * s, h - 24 * s), (w - 66 * s, h - 34 * s), (w - 74 * s, h - 58 * s)),
          4, 18 * s, dark, (c(st.ink, 0.45), dark), dark, 12)


def _leaves(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    _wash(p, w, h, c(st.accent, 0.0), c(st.accent, 0.14))
    greens = (c(st.accent_dark, 0.42), c(st.accent, 0.62))
    rib = c(st.accent, 0.22)
    stem = c(st.accent_dark, 0.45)
    _vine(p, ((-6 * s, h + 6 * s), (26 * s, h - 50 * s), (4 * s, h - 92 * s), (30 * s, h - 132 * s)),
          6, 28 * s, stem, greens, rib, 21, 0.4)
    _vine(p, ((w + 6 * s, h - 10 * s), (w - 44 * s, h - 70 * s), (w - 8 * s, h - 150 * s), (w - 46 * s, h - 210 * s)),
          8, 32 * s, stem, greens, rib, 22, 0.4)
    _vine(p, ((w + 6 * s, -6 * s), (w - 30 * s, 20 * s), (w - 26 * s, 50 * s), (w - 60 * s, 80 * s)),
          5, 24 * s, stem, (greens[1], greens[0]), rib, 23, 0.4)
    _vine(p, ((-6 * s, 40 * s), (18 * s, 46 * s), (26 * s, 62 * s), (34 * s, 84 * s)), 3, 20 * s, stem,
          (greens[1], greens[0]), rib, 24, 0.4)


def _blossom(p: QPainter, x: float, y: float, rad: float, angle: float, petal: QColor, middle: QColor) -> None:
    p.save()
    p.translate(x, y)
    p.rotate(angle)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(petal)
    for _i in range(5):
        p.drawEllipse(QRectF(-rad * 0.34, -rad * 1.02, rad * 0.68, rad * 0.86))
        p.rotate(72)
    p.setBrush(middle)
    p.drawEllipse(QPointF(0, 0), rad * 0.24, rad * 0.24)
    p.restore()


def _sakura(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    band, _e = _wave(w, h, h - 46 * s, 10 * s, 380 * s, 0.6, 0.2)
    p.fillPath(band, c(st.accent, 0.12))
    band, _e = _wave(w, h, h - 24 * s, 8 * s, 300 * s, 2.4, 0.25)
    p.fillPath(band, c(st.accent, 0.22))
    wood = c(st.muted, 0.6)
    main = QPainterPath(QPointF(w + 8 * s, 12 * s))
    main.cubicTo(w - 50 * s, 18 * s, w - 92 * s, 66 * s, w - 158 * s, 78 * s)
    _stroke(p, main, wood, 5 * s)
    twigs = []
    for t, dx, dy in ((0.35, 26 * s, 64 * s), (0.62, -40 * s, -46 * s), (0.82, 8 * s, 52 * s)):
        a = main.pointAtPercent(t)
        twig = QPainterPath(a)
        twig.quadTo(a.x() + dx * 0.2, a.y() + dy * 0.7, a.x() + dx, a.y() + dy)
        _stroke(p, twig, wood, 2.6 * s)
        twigs.append(twig)
    petal, light, middle = c(st.accent, 0.72), c(st.accent, 0.5), c(st.accent_dark, 0.7)
    r = random.Random(31)
    for path, n in ((main, 7), *((tw, 3) for tw in twigs)):
        for i in range(n):
            pt = path.pointAtPercent(0.25 + 0.75 * (i + r.random() * 0.6) / n)
            off = r.uniform(-7, 7) * s
            _blossom(p, pt.x() + off, pt.y() + r.uniform(-6, 6) * s, (6 + 4 * r.random()) * s, r.uniform(0, 72),
                     petal if r.random() < 0.6 else light, middle)
    for x, y, rr in _scatter(w, h, 40 * s, 33, lambda e: 0.06 + 0.5 * e ** 2):
        if x < w * 0.35 and y < h * 0.6:
            continue
        p.save()
        p.translate(x, y)
        p.rotate(rr.uniform(0, 180))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c(st.accent, 0.35 + 0.25 * rr.random()))
        p.drawEllipse(QRectF(-3 * s, -1.8 * s, 6 * s, 3.6 * s))
        p.restore()


def _ocean(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    _wash(p, w, h, c(st.accent, 0.05), c(st.accent, 0.0))
    for k, (dy, t, amp, ln, ph) in enumerate(((112, 0.12, 9, 300, 0.2), (84, 0.2, 10, 250, 1.6),
                                               (56, 0.3, 11, 210, 3.0), (28, 0.42, 9, 180, 4.4))):
        band, edge = _wave(w, h, h - dy * s, amp * s, ln * s, ph, 0.5)
        p.fillPath(band, c(st.accent, t))
        _stroke(p, edge, c(st.accent, t * 0.35), 1.8 * s)
        r = random.Random(40 + k)
        for _i in range(int(w / (26 * s))):
            x = r.uniform(0, w)
            pt = edge.pointAtPercent(max(0.0, min(1.0, x / max(1.0, w))))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(c(st.accent, t * 0.3))
            p.drawEllipse(QPointF(pt.x(), pt.y() + 4 * s), 1.6 * s, 1.6 * s)
    gull = c(st.muted, 0.4)
    for gx, gy, gs in ((0.14, 0.1, 1.0), (0.22, 0.06, 0.75), (0.3, 0.13, 0.6)):
        x, y, z = w * gx, h * gy, 7 * s * gs
        path = QPainterPath(QPointF(x - z, y))
        path.quadTo(x - z * 0.5, y - z * 0.6, x, y)
        path.quadTo(x + z * 0.5, y - z * 0.6, x + z, y)
        _stroke(p, path, gull, 1.4 * s)


def _coffee(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    band, edge = _wave(w, h, h - 30 * s, 6 * s, 260 * s, 1.0, 0.3)
    p.fillPath(band, c(st.accent_dark, 0.1))
    band, edge = _wave(w, h, h - 14 * s, 5 * s, 200 * s, 2.5, 0.3)
    p.fillPath(band, c(st.accent_dark, 0.17))
    for x, y, r in _scatter(w, h * 0.8, 70 * s, 51, lambda e: 0.05 + 0.45 * e ** 3):
        p.save()
        p.translate(x, y)
        p.rotate(r.uniform(0, 180))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c(st.accent_dark, 0.22))
        p.drawEllipse(QRectF(-4.5 * s, -6 * s, 9 * s, 12 * s))
        _stroke(p, _line(0, -4.5 * s, 0, 4.5 * s), c(st.accent_dark, 0.06), 1.3 * s)
        p.restore()
    cx, top, bottom = w - 66 * s, h - 96 * s, h - 40 * s
    outline, body = c(st.ink, 0.4), c(st.paper_dark, 0.9)
    p.setPen(QPen(outline, 1.6 * s))
    p.setBrush(c(st.accent_dark, 0.32))
    p.drawEllipse(QPointF(cx, bottom + 4 * s), 54 * s, 10 * s)          # the saucer
    handle = QPainterPath(QPointF(cx + 30 * s, top + 14 * s))
    handle.cubicTo(cx + 58 * s, top + 8 * s, cx + 56 * s, top + 44 * s, cx + 24 * s, top + 42 * s)
    _stroke(p, handle, outline, 9 * s)
    _stroke(p, handle, body, 5.5 * s)
    cup = QPainterPath(QPointF(cx - 36 * s, top))
    cup.cubicTo(cx - 36 * s, top + 40 * s, cx - 24 * s, bottom, cx, bottom)
    cup.cubicTo(cx + 24 * s, bottom, cx + 36 * s, top + 40 * s, cx + 36 * s, top)
    cup.closeSubpath()
    p.setPen(QPen(outline, 1.6 * s))
    p.setBrush(body)
    p.drawPath(cup)
    p.drawEllipse(QPointF(cx, top), 36 * s, 8 * s)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(c(st.accent_dark, 0.78))
    p.drawEllipse(QPointF(cx, top + 1 * s), 30 * s, 5.5 * s)
    p.setBrush(c(st.accent, 0.55))
    p.drawEllipse(QPointF(cx - 6 * s, top + 0.5 * s), 9 * s, 2.2 * s)
    steam = c(st.muted, 0.38)
    for k, dx in enumerate((-14, 0, 14)):
        x = cx + dx * s
        path = QPainterPath(QPointF(x, top - 10 * s))
        path.cubicTo(x - 9 * s, top - 22 * s, x + 9 * s, top - 32 * s, x, top - (46 + 6 * (k % 2)) * s)
        _stroke(p, path, steam, 2.4 * s)


_CAT = ("X.......X", "XX.....XX", "XXXXXXXXX", "X.XXXXX.X", "XXXX.XXXX", ".XXXXXXX.", "..XXXXX..")


def _terminal(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    step = 18 * s
    grid = QPen(c(st.accent, 0.09), 1)
    p.setPen(grid)
    x = step / 2
    while x < w:
        p.drawLine(QPointF(x, 0), QPointF(x, h))
        x += step
    y = step / 2
    while y < h:
        p.drawLine(QPointF(0, y), QPointF(w, y))
        y += step
    g = QRadialGradient(QPointF(w / 2, h / 2), math.hypot(w, h) * 0.6)
    g.setColorAt(0.5, QColor(0, 0, 0, 0))
    g.setColorAt(1, QColor(0, 0, 0, 110 if c.dark else 24))
    p.fillRect(QRectF(0, 0, w, h), g)
    f = QFont("Consolas")
    f.setPixelSize(max(8, int(11 * s)))
    f.setBold(True)
    p.setFont(f)
    p.setPen(c(st.accent, 0.24))
    p.drawText(QPointF(10 * s, h - 30 * s), "cat@pixel:~$ purr --loud")
    p.setPen(c(st.accent, 0.45))
    p.drawText(QPointF(10 * s, h - 12 * s), "> _")
    px = 3.4 * s
    ox, oy = w - 14 * s - len(_CAT[0]) * px, h - 14 * s - len(_CAT) * px
    col = c(st.accent, 0.5)
    for j, row in enumerate(_CAT):
        for i, ch in enumerate(row):
            if ch == "X":
                p.fillRect(QRectF(ox + i * px, oy + j * px, px + 0.5, px + 0.5), col)


def _meadow(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    _wash(p, w, h, c(st.paper_dark, 0.0), c(st.paper_dark, 0.35))
    r = random.Random(61)
    x = -4 * s
    while x < w + 6 * s:
        tall = (14 + 26 * r.random()) * s * (1.25 if x < w * 0.25 or x > w * 0.75 else 0.7)
        lean = r.uniform(-8, 8) * s
        blade = QPainterPath(QPointF(x - 2.4 * s, h + 1))
        blade.quadTo(x + lean * 0.4, h - tall * 0.6, x + lean, h - tall)
        blade.quadTo(x + lean * 0.4 + 1.2 * s, h - tall * 0.5, x + 2.4 * s, h + 1)
        p.fillPath(blade, c(st.accent_dark, 0.16 + 0.16 * r.random()))
        x += (5 + 5 * r.random()) * s
    greens = (c(st.accent_dark, 0.3), c(st.ink, 0.18))
    stem = c(st.accent_dark, 0.36)
    _vine(p, ((w + 6 * s, 20 * s), (w - 30 * s, 50 * s), (w - 36 * s, 110 * s), (w - 78 * s, 170 * s)),
          9, 22 * s, stem, greens, stem, 62, round_leaves=True)
    _vine(p, ((-6 * s, h - 14 * s), (22 * s, h - 40 * s), (20 * s, h - 76 * s), (40 * s, h - 108 * s)),
          6, 20 * s, stem, (greens[1], greens[0]), stem, 63, round_leaves=True)
    _vine(p, ((w + 6 * s, h - 60 * s), (w - 26 * s, h - 80 * s), (w - 30 * s, h - 110 * s), (w - 52 * s, h - 130 * s)),
          5, 18 * s, stem, greens, stem, 64, round_leaves=True)


# ---------------------------------------------------------------- two more pictures for every style
def _edge(x: float, y: float, w: float, h: float) -> float:
    """0 in the middle of the picture .. 1 at its edge."""
    return min(1.0, max(abs(x - w / 2) / max(1.0, w / 2), abs(y - h / 2) / max(1.0, h / 2)))


def _pixels(p: QPainter, pattern: tuple[str, ...], x: float, y: float, px: float, col: QColor) -> None:
    """A little pixel-art figure ('X' = a pixel)."""
    for j, row in enumerate(pattern):
        for i, ch in enumerate(row):
            if ch == "X":
                p.fillRect(QRectF(x + i * px, y + j * px, px + 0.5, px + 0.5), col)


def _heart(x: float, y: float, r: float) -> QPainterPath:
    path = QPainterPath(QPointF(x, y + r * 0.9))
    path.cubicTo(x - r * 1.4, y - r * 0.1, x - r * 0.7, y - r * 1.1, x, y - r * 0.35)
    path.cubicTo(x + r * 0.7, y - r * 1.1, x + r * 1.4, y - r * 0.1, x, y + r * 0.9)
    return path


def _petal(p: QPainter, x: float, y: float, s: float, angle: float, col: QColor) -> None:
    p.save()
    p.translate(x, y)
    p.rotate(angle)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(col)
    p.drawEllipse(QRectF(-3 * s, -1.8 * s, 6 * s, 3.6 * s))
    p.restore()


def _stars(p: QPainter, w: float, h: float, s: float, c: _Pal, seed: int, cell: float = 44) -> None:
    st = c.st
    for x, y, r in _scatter(w, h, cell * s, seed, lambda e: 0.5):
        if r.random() < 0.22:
            _sparkle(p, x, y, (2.2 + 2.6 * r.random()) * s, c(st.text, 0.45 + 0.3 * r.random()))
        else:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(c(st.text, 0.22 + 0.3 * r.random()))
            rad = (0.6 + 1.0 * r.random()) * s
            p.drawEllipse(QPointF(x, y), rad, rad)


def _vignette(p: QPainter, w: float, h: float, c: _Pal) -> None:
    g = QRadialGradient(QPointF(w / 2, h / 2), math.hypot(w, h) * 0.6)
    g.setColorAt(0.5, QColor(0, 0, 0, 0))
    g.setColorAt(1, QColor(0, 0, 0, 110 if c.dark else 24))
    p.fillRect(QRectF(0, 0, w, h), g)


def _yarn_ball(p: QPainter, x: float, y: float, r: float, body: QColor, line: QColor, seed: int) -> None:
    ball = QPainterPath()
    ball.addEllipse(QPointF(x, y), r, r)
    p.fillPath(ball, body)
    p.save()
    p.setClipPath(ball)
    rr = random.Random(seed)
    for ang in (rr.uniform(10, 40), rr.uniform(100, 140)):
        p.save()
        p.translate(x, y)
        p.rotate(ang)
        for k in range(-2, 3):
            arc = QPainterPath(QPointF(-r * 1.1, k * r * 0.36))
            arc.quadTo(0, k * r * 0.36 - r * 0.42, r * 1.1, k * r * 0.36)
            _stroke(p, arc, line, max(1.0, r * 0.07))
        p.restore()
    p.restore()


def _yarn(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    _wash(p, w, h, c(st.paper_dark, 0.0), c(st.paper_dark, 0.4))
    thread = QPainterPath(QPointF(w - 76 * s, h - 22 * s))
    thread.cubicTo(w * 0.62, h + 12 * s, w * 0.42, h - 64 * s, 58 * s, h - 24 * s)
    _stroke(p, thread, c(st.accent, 0.42), 2 * s)
    hang = QPainterPath(QPointF(w - 34 * s, 56 * s))
    hang.cubicTo(w - 26 * s, 100 * s, w - 4 * s, 124 * s, w - 14 * s, 176 * s)
    _stroke(p, hang, c(st.link, 0.35), 1.6 * s)
    for x, y, r, col, seed in ((w - 48 * s, h - 42 * s, 34 * s, st.accent, 1), (38 * s, h - 30 * s, 22 * s, st.link, 2),
                               (w - 34 * s, 40 * s, 17 * s, st.muted, 3)):
        _yarn_ball(p, x, y, r, c(col, 0.38), c(col, 0.62), seed)
    for x, y, r in _scatter(w, h * 0.8, 90 * s, 4, lambda e: 0.05 + 0.4 * e ** 2):
        p.fillPath(_heart(x, y, (4 + 3 * r.random()) * s), c(st.accent, 0.25))


def _peek(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    _wash(p, w, h, c(st.paper_dark, 0.0), c(st.paper_dark, 0.3))
    fur, dark, pink = c(st.ink, 0.22), c(st.ink, 0.6), c(st.accent, 0.6)
    cx, top = w - 80 * s, h - 54 * s
    head = QPainterPath()
    head.addEllipse(QPointF(cx, h + 6 * s), 50 * s, 60 * s)
    for side in (-1, 1):
        ear = QPainterPath(QPointF(cx + side * 46 * s, top + 30 * s))
        ear.lineTo(cx + side * 38 * s, top - 18 * s)
        ear.lineTo(cx + side * 10 * s, top + 6 * s)
        ear.closeSubpath()
        head = head.united(ear)
    p.fillPath(head, fur)
    p.setPen(Qt.PenStyle.NoPen)
    for side in (-1, 1):
        inner = QPainterPath(QPointF(cx + side * 38 * s, top + 18 * s))
        inner.lineTo(cx + side * 35 * s, top - 6 * s)
        inner.lineTo(cx + side * 20 * s, top + 8 * s)
        inner.closeSubpath()
        p.fillPath(inner, pink)
        eye = QPainterPath(QPointF(cx + side * 26 * s, top + 30 * s))     # (happy, closed eyes)
        eye.quadTo(cx + side * 18 * s, top + 21 * s, cx + side * 10 * s, top + 30 * s)
        _stroke(p, eye, dark, 2.6 * s)
        for k in (-1, 1):
            _stroke(p, _line(cx + side * 30 * s, top + 42 * s + k * 3 * s, cx + side * 62 * s, top + 38 * s + k * 9 * s),
                    dark, 1.1 * s)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c(st.accent, 0.35))
        p.drawEllipse(QPointF(cx + side * 28 * s, top + 40 * s), 6 * s, 3.5 * s)
        p.setBrush(fur)
        p.drawEllipse(QPointF(cx + side * 34 * s, h - 2 * s), 15 * s, 10 * s)          # its paws on the edge
        for t in (-1, 0, 1):
            _stroke(p, _line(cx + side * 34 * s + t * 5 * s, h - 9 * s, cx + side * 34 * s + t * 5 * s, h - 4 * s),
                    dark, 1.1 * s)
    nose = QPainterPath(QPointF(cx - 4 * s, top + 35 * s))
    nose.lineTo(cx + 4 * s, top + 35 * s)
    nose.lineTo(cx, top + 39 * s)
    nose.closeSubpath()
    p.fillPath(nose, pink)
    mouth = QPainterPath(QPointF(cx - 6 * s, top + 42 * s))
    mouth.quadTo(cx - 3 * s, top + 46 * s, cx, top + 41 * s)
    mouth.quadTo(cx + 3 * s, top + 46 * s, cx + 6 * s, top + 42 * s)
    _stroke(p, mouth, dark, 1.3 * s)
    for dx, dy, r in ((-74, -20, 6), (-92, -44, 4.5), (-66, -60, 3.5)):
        p.fillPath(_heart(cx + dx * s, top + dy * s, r * s), c(st.accent, 0.45))


def _dots(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    g = QRadialGradient(QPointF(w, 0), max(w, h) * 0.7)
    g.setColorAt(0, c(st.link, 0.08))
    g.setColorAt(1, c(st.link, 0.0, 0))
    p.fillRect(QRectF(0, 0, w, h), g)
    step = 15 * s
    p.setPen(Qt.PenStyle.NoPen)
    y = step / 2
    while y < h:
        x = step / 2
        while x < w:
            p.setBrush(c(st.text, 0.05 + 0.16 * _edge(x, y, w, h) ** 2))
            p.drawEllipse(QPointF(x, y), 1.05 * s, 1.05 * s)
            x += step
        y += step


def _shapes(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    for x, y, r, col, t in ((0.04, 0.06, 130, "#8fb3ff", 0.34), (0.98, 0.94, 160, "#ffb3c7", 0.34),
                            (0.0, 0.96, 95, "#ffe08a", 0.4), (1.0, 0.16, 80, "#b9a6ff", 0.3)):
        g = QRadialGradient(QPointF(w * x, h * y), r * s)
        g.setColorAt(0, c(col, t))
        g.setColorAt(0.55, c(col, t * 0.55))
        g.setColorAt(1, c(col, 0.0, 0))
        p.fillRect(QRectF(0, 0, w, h), g)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(c(st.text, 0.1), 1.3 * s))
    for x, y, r in ((0.08, 0.1, 46), (0.95, 0.9, 60), (0.93, 0.2, 18)):
        p.drawEllipse(QPointF(w * x, h * y), r * s, r * s)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(c("#8fb3ff", 0.4))
    p.drawEllipse(QPointF(w * 0.9, h * 0.78), 7 * s, 7 * s)
    p.setBrush(c("#ffb3c7", 0.5))
    p.drawEllipse(QPointF(w * 0.12, h * 0.82), 5 * s, 5 * s)


def _hexes(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    light = "#ffffff" if c.dark else st.ink
    r = 15 * s
    dx, dy = r * math.sqrt(3), r * 1.5
    p.setBrush(Qt.BrushStyle.NoBrush)
    row, y = 0, 0.0
    while y < h + r:
        x = dx / 2 if row % 2 else 0.0
        while x < w + dx:
            e = _edge(x, y, w, h)
            if e > 0.4:
                hexp = QPainterPath(QPointF(x + r * 0.9 * math.cos(math.radians(30)),
                                            y + r * 0.9 * math.sin(math.radians(30))))
                for k in range(1, 6):
                    a = math.radians(30 + 60 * k)
                    hexp.lineTo(x + r * 0.9 * math.cos(a), y + r * 0.9 * math.sin(a))
                hexp.closeSubpath()
                f = ((e - 0.4) / 0.6) ** 1.3
                rr = random.Random(int(x * 7 + y * 131))
                if rr.random() < 0.16 * f:
                    p.fillPath(hexp, c(st.link, 0.12 + 0.12 * rr.random()))
                p.setPen(QPen(c(light, 0.04 + 0.14 * f), 1.1 * s))
                p.drawPath(hexp)
            x += dx
        y += dy
        row += 1


def _glow(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    for x, y, r, col, t in ((0.0, 0.0, 0.75, st.link, 0.3), (1.0, 1.0, 0.85, "#b58cff", 0.3),
                            (1.0, 0.08, 0.38, "#ff8fab", 0.16)):
        g = QRadialGradient(QPointF(w * x, h * y), max(w, h) * r)
        g.setColorAt(0, c(col, t))
        g.setColorAt(1, c(col, 0.0, 0))
        p.fillRect(QRectF(0, 0, w, h), g)
    for k in range(3):
        arc = QPainterPath(QPointF(-10 * s, h * (0.8 + 0.05 * k)))
        arc.cubicTo(w * 0.3, h * (0.66 + 0.05 * k), w * 0.7, h * (1.0 - 0.04 * k), w + 10 * s, h * (0.84 + 0.04 * k))
        _stroke(p, arc, c("#b58cff" if k == 1 else st.link, 0.16 + 0.06 * k), 1.3 * s)


def _aurora(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    _wash(p, w, h, c(st.ink, 0.38), c(st.paper_dark, 0.55))
    _stars(p, w, h * 0.85, s, c, 71, 50)
    steps = max(8, int(w / 5))
    for col, y0, amp, ln, ph, tall in (("#5ef0c0", 0.2, 16, 380, 0.3, 80), ("#9b7bff", 0.3, 13, 300, 1.9, 60),
                                       (st.accent, 0.13, 10, 460, 3.1, 44)):
        base = []
        for i in range(steps + 1):
            x = w * i / steps
            a = 2 * math.pi * x / (ln * s) + ph
            base.append(QPointF(x, h * y0 + amp * s * (math.sin(a) + 0.4 * math.sin(2 * a + ph))))
        curtain = QPainterPath(base[0])
        for pt in base[1:]:
            curtain.lineTo(pt)
        for pt in reversed(base):
            curtain.lineTo(pt.x(), pt.y() - tall * s * (0.7 + 0.3 * math.sin(pt.x() / (37 * s) + ph)))
        curtain.closeSubpath()
        g = QLinearGradient(0, h * y0 - (tall + amp) * s, 0, h * y0 + amp * s)
        g.setColorAt(0, c(col, 0.0, 0))
        g.setColorAt(0.7, c(col, 0.32, 200))
        g.setColorAt(1, c(col, 0.18, 90))
        p.fillPath(curtain, g)
    for t, base_y, seed in ((0.42, 54, 72), (0.62, 30, 73)):
        r = random.Random(seed)
        hills = QPainterPath(QPointF(-4 * s, h + 2))
        x = -4 * s
        while x < w + 40 * s:
            x += (30 + 40 * r.random()) * s
            hills.lineTo(x, h - (base_y + 30 * r.random()) * s)
            x += (24 + 30 * r.random()) * s
            hills.lineTo(x, h - (base_y * 0.5 + 10 * r.random()) * s)
        hills.lineTo(x, h + 2)
        hills.closeSubpath()
        p.fillPath(hills, c(st.ink, t))


def _city(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    _wash(p, w, h, c(st.ink, 0.32), c(st.accent, 0.14))
    _stars(p, w, h * 0.6, s, c, 81, 46)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(c(st.text, 0.85))
    p.drawEllipse(QPointF(42 * s, 40 * s), 11 * s, 11 * s)
    for layer, (tall, t, seed) in enumerate(((64, 0.38, 82), (40, 0.62, 83))):
        r = random.Random(seed)
        x = -6 * s
        while x < w:
            bw = (18 + 22 * r.random()) * s
            ex = abs(x + bw / 2 - w / 2) / max(1.0, w / 2)
            bh = tall * (0.45 + 0.6 * r.random()) * (0.6 + 0.8 * ex) * s
            p.fillRect(QRectF(x, h - bh, bw - 2 * s, bh + 2), c(st.ink, t))
            if layer == 0 and r.random() < 0.3:
                p.fillRect(QRectF(x + bw / 2 - s, h - bh - 9 * s, 2 * s, 9 * s), c(st.ink, t))
            if layer == 1:
                wy = h - bh + 6 * s
                while wy < h - 6 * s:
                    wx = x + 4 * s
                    while wx < x + bw - 8 * s:
                        if r.random() < 0.32:
                            p.fillRect(QRectF(wx, wy, 3 * s, 4 * s), c("#ffd27a", 0.55))
                        wx += 7 * s
                    wy += 9 * s
            x += bw


def _monstera_leaf(length: float, width: float) -> QPainterPath:
    leaf = QPainterPath(QPointF(0, 0))
    leaf.cubicTo(length * 0.15, -width, length * 0.85, -width * 0.9, length, 0)
    leaf.cubicTo(length * 0.85, width * 0.9, length * 0.15, width, 0, 0)
    cuts = QPainterPath()
    for k in range(1, 5):
        t = k / 5.2
        for side in (-1, 1):
            slit = QPainterPath(QPointF(length * (t - 0.03), side * width * 1.3))
            slit.lineTo(length * (t + 0.09), side * width * 1.3)
            slit.lineTo(length * (t + 0.01), side * width * 0.3)
            slit.closeSubpath()
            cuts.addPath(slit)
    return leaf.subtracted(cuts)


def _monstera(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    _wash(p, w, h, c(st.accent, 0.0), c(st.accent, 0.12))
    for x, y, ang, ln, col, t in ((-18 * s, -14 * s, 38, 120, st.accent_dark, 0.36),
                                  (w + 22 * s, h + 12 * s, 212, 160, st.accent, 0.55),
                                  (-14 * s, h + 8 * s, -52, 110, st.accent, 0.5),
                                  (w + 10 * s, 40 * s, 160, 70, st.accent_dark, 0.3)):
        p.save()
        p.translate(x, y)
        p.rotate(ang)
        p.fillPath(_monstera_leaf(ln * s, ln * 0.4 * s), c(col, t))
        _stroke(p, _line(0, 0, ln * 0.92 * s, 0), c(st.accent_dark, t * 0.8), 1.6 * s)
        p.restore()


def _drop(x: float, y: float, r: float) -> QPainterPath:
    drop = QPainterPath()
    drop.addEllipse(QPointF(x, y), r, r)
    tip = QPainterPath(QPointF(x, y - r * 2.0))
    tip.lineTo(x - r * 0.94, y - r * 0.3)
    tip.lineTo(x + r * 0.94, y - r * 0.3)
    tip.closeSubpath()
    return drop.united(tip)


def _shiny_drop(p: QPainter, x: float, y: float, rad: float, body: QColor) -> None:
    p.fillPath(_drop(x, y, rad), body)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(255, 255, 255, 190))
    p.drawEllipse(QPointF(x - rad * 0.35, y - rad * 0.15), rad * 0.22, rad * 0.32)


def _dew(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    _wash(p, w, h, c(st.accent, 0.0), c(st.accent, 0.1))
    for x, y, r in _scatter(w, h * 0.86, 40 * s, 101, lambda e: 0.06 + 0.75 * e ** 2):
        _shiny_drop(p, x, y, (3 + 5 * r.random()) * s, c(st.accent, 0.3 + 0.2 * r.random()))
    greens = (c(st.accent_dark, 0.36), c(st.accent, 0.5))
    _vine(p, ((-6 * s, h + 4 * s), (14 * s, h - 30 * s), (8 * s, h - 50 * s), (24 * s, h - 76 * s)), 4, 22 * s,
          greens[0], greens, c(st.accent, 0.2), 102, 0.4)
    p.setBrush(Qt.BrushStyle.NoBrush)
    for cx, k in ((w * 0.3, 3), (w * 0.78, 2)):
        for i in range(k):
            p.setPen(QPen(c(st.accent_dark, 0.3 - 0.07 * i), 1.3 * s))
            p.drawEllipse(QPointF(cx, h - 16 * s), (12 + 14 * i) * s, (3.5 + 4 * i) * s)


def _fuji(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    _wash(p, w, h, c(st.accent, 0.0), c(st.accent, 0.14))
    cx, peak = w * 0.64, h - 112 * s
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(c(st.accent, 0.42))
    p.drawEllipse(QPointF(cx + 52 * s, peak - 6 * s), 34 * s, 34 * s)
    hill = QPainterPath(QPointF(cx - 200 * s, h + 2))
    hill.quadTo(cx - 70 * s, h - 40 * s, cx - 22 * s, peak + 4 * s)
    hill.lineTo(cx + 22 * s, peak + 4 * s)
    hill.quadTo(cx + 70 * s, h - 40 * s, cx + 200 * s, h + 2)
    hill.closeSubpath()
    p.fillPath(hill, c(st.muted, 0.42))
    snow = QPainterPath(QPointF(0, 0))
    snow.lineTo(w, 0)
    snow.lineTo(w, peak + 30 * s)
    for i in range(9):
        snow.lineTo(cx + 60 * s - i * 15 * s, peak + (30 + (8 if i % 2 else -6)) * s)
    snow.lineTo(0, peak + 30 * s)
    snow.closeSubpath()
    p.fillPath(hill.intersected(snow), c("#ffffff", 0.85))
    for y, x0, x1 in ((h - 70 * s, cx - 120 * s, cx - 20 * s), (h - 52 * s, cx + 10 * s, cx + 130 * s)):
        band = QPainterPath()
        band.addRoundedRect(QRectF(x0, y, x1 - x0, 9 * s), 4.5 * s, 4.5 * s)
        p.fillPath(band, c(st.paper, 0.9))
    band, _e = _wave(w, h, h - 22 * s, 7 * s, 300 * s, 1.4, 0.2)
    p.fillPath(band, c(st.accent_dark, 0.2))
    for x, y, r in _scatter(w, h * 0.7, 60 * s, 111, lambda e: 0.05 + 0.45 * e ** 2):
        _petal(p, x, y, s, r.uniform(0, 180), c(st.accent, 0.45))


def _lanterns(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    band, _e = _wave(w, h, h - 26 * s, 8 * s, 320 * s, 2.0, 0.25)
    p.fillPath(band, c(st.accent, 0.16))
    rope = QPainterPath(QPointF(-10 * s, 14 * s))
    rope.quadTo(w / 2, 70 * s, w + 10 * s, 12 * s)
    _stroke(p, rope, c(st.muted, 0.5), 1.4 * s)
    n = max(5, int(w / (62 * s)))
    r = random.Random(121)
    for i in range(n):
        t = (i + 0.5) / n
        if abs(t - 0.5) < 0.24:
            continue
        top = rope.pointAtPercent(t)
        cx, cy = top.x(), top.y() + (24 + 14 * r.random()) * s
        _stroke(p, _line(cx, top.y(), cx, cy - 18 * s), c(st.muted, 0.5), 1.1 * s)
        glow = QRadialGradient(QPointF(cx, cy), 36 * s)
        glow.setColorAt(0, c(st.accent, 0.3, 200))
        glow.setColorAt(1, c(st.accent, 0.0, 0))
        p.fillRect(QRectF(cx - 36 * s, cy - 36 * s, 72 * s, 72 * s), glow)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c(st.accent_dark if i % 2 else st.accent, 0.6))
        p.drawEllipse(QPointF(cx, cy), 14 * s, 17 * s)
        for k in (-1, 0, 1):
            rib = QPainterPath(QPointF(cx + k * 7 * s, cy - 16 * s))
            rib.quadTo(cx + k * 12 * s, cy, cx + k * 7 * s, cy + 16 * s)
            _stroke(p, rib, c(st.accent_dark, 0.8), 1.0 * s)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c(st.ink, 0.5))
        p.drawRect(QRectF(cx - 7 * s, cy - 19 * s, 14 * s, 4 * s))
        p.drawRect(QRectF(cx - 7 * s, cy + 15 * s, 14 * s, 4 * s))
        _stroke(p, _line(cx, cy + 19 * s, cx, cy + 28 * s), c(st.accent_dark, 0.6), 1.6 * s)
    for x, y, rr in _scatter(w, h, 56 * s, 122, lambda e: 0.04 + 0.35 * e ** 2):
        if y > 90 * s:
            _petal(p, x, y, s, rr.uniform(0, 180), c(st.accent, 0.4))


def _fish(p: QPainter, x: float, y: float, size: float, left: bool, col: QColor, eye: QColor) -> None:
    p.save()
    p.translate(x, y)
    if left:
        p.scale(-1, 1)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(col)
    p.drawEllipse(QRectF(-size, -size * 0.5, size * 2, size))
    tail = QPainterPath(QPointF(-size * 0.85, 0))
    tail.lineTo(-size * 1.6, -size * 0.55)
    tail.lineTo(-size * 1.6, size * 0.55)
    tail.closeSubpath()
    p.fillPath(tail, col)
    p.setBrush(eye)
    p.drawEllipse(QPointF(size * 0.5, -size * 0.1), size * 0.13, size * 0.13)
    p.restore()


def _reef(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    _wash(p, w, h, c(st.accent, 0.04), c(st.accent, 0.26))
    band, _e = _wave(w, h, h - 18 * s, 4 * s, 220 * s, 0.7, 0.3)
    p.fillPath(band, c("#e8d5a3", 0.45))
    r = random.Random(131)
    for x in (14 * s, 30 * s, 46 * s, w - 52 * s, w - 34 * s, w - 18 * s):
        tall = (60 + 50 * r.random()) * s
        weed = QPainterPath(QPointF(x, h))
        y, k = h, 0
        while y > h - tall:
            y2 = y - 18 * s
            weed.quadTo(x + (9 if k % 2 else -9) * s, (y + y2) / 2, x, y2)
            y, k = y2, k + 1
        _stroke(p, weed, c("#2f9e6e", 0.42 + 0.15 * r.random()), 4 * s)
    p.setBrush(Qt.BrushStyle.NoBrush)
    for x, y, rr in _scatter(w, h * 0.85, 34 * s, 132, lambda e: 0.04 + 0.7 * e ** 2.5):
        p.setPen(QPen(c(st.accent_dark, 0.35), 1.1 * s))
        rad = (1.8 + 4 * rr.random()) * s
        p.drawEllipse(QPointF(x, y), rad, rad)
    eye = c(st.ink, 0.7)
    _fish(p, w * 0.12, h * 0.34, 11 * s, False, c("#ff9f5a", 0.55), eye)
    _fish(p, w * 0.88, h * 0.55, 13 * s, True, c(st.accent_dark, 0.4), eye)
    _fish(p, w * 0.82, h * 0.2, 8 * s, True, c("#ffcf5a", 0.55), eye)


def _starfish(x: float, y: float, r: float) -> QPainterPath:
    path = QPainterPath(QPointF(x, y - r))
    for k in range(1, 10):
        a = math.radians(-90 + 36 * k)
        rad = r if k % 2 == 0 else r * 0.45
        path.lineTo(x + rad * math.cos(a), y + rad * math.sin(a))
    path.closeSubpath()
    return path


def _gulls(p: QPainter, w: float, h: float, s: float, col: QColor, where: tuple[tuple[float, float, float], ...]) -> None:
    for gx, gy, gs in where:
        x, y, z = w * gx, h * gy, 7 * s * gs
        path = QPainterPath(QPointF(x - z, y))
        path.quadTo(x - z * 0.5, y - z * 0.6, x, y)
        path.quadTo(x + z * 0.5, y - z * 0.6, x + z, y)
        _stroke(p, path, col, 1.4 * s)


def _beach(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    sun = QRadialGradient(QPointF(w - 40 * s, 40 * s), 60 * s)
    sun.setColorAt(0, c("#ffd36b", 0.35))
    sun.setColorAt(1, c("#ffd36b", 0.0, 0))
    p.fillRect(QRectF(0, 0, w, h), sun)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(c("#ffc94a", 0.6))
    p.drawEllipse(QPointF(w - 40 * s, 40 * s), 18 * s, 18 * s)
    band, _e = _wave(w, h, h - 66 * s, 5 * s, 240 * s, 0.9, 0.3)
    p.fillPath(band, c(st.accent, 0.32))
    band, edge = _wave(w, h, h - 34 * s, 4 * s, 200 * s, 2.2, 0.3)
    p.fillPath(band, c("#f0d49a", 0.55))
    _stroke(p, edge, c("#ffffff", 0.9), 2.2 * s)
    p.fillPath(_starfish(34 * s, h - 15 * s, 10 * s), c("#ff8a65", 0.6))
    p.save()
    p.translate(w - 44 * s, h - 12 * s)
    shell = QPainterPath(QPointF(0, 4 * s))
    shell.arcTo(QRectF(-11 * s, -11 * s, 22 * s, 22 * s), 200, -220)
    shell.closeSubpath()
    p.fillPath(shell, c("#f7b6a0", 0.6))
    for a in (-60, -30, 0, 30, 60):
        _stroke(p, _line(0, 4 * s, 9 * s * math.sin(math.radians(a)), -9 * s * math.cos(math.radians(a))),
                c("#d98a73", 0.6), 0.9 * s)
    p.restore()
    green = (c("#3f9e5a", 0.42), c("#3f9e5a", 0.3))
    _vine(p, ((-6 * s, -6 * s), (20 * s, 6 * s), (40 * s, 22 * s), (64 * s, 52 * s)), 9, 22 * s, green[0], green,
          green[0], 141, 0.18)
    _vine(p, ((-6 * s, 2 * s), (24 * s, 30 * s), (22 * s, 50 * s), (30 * s, 80 * s)), 7, 18 * s, green[0], green,
          green[0], 142, 0.18)
    _gulls(p, w, h, s, c(st.muted, 0.4), ((0.55, 0.08, 1.0), (0.64, 0.05, 0.7)))


def _books(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    _wash(p, w, h, c(st.paper_dark, 0.0), c(st.paper_dark, 0.4))
    cols = (st.accent_dark, st.accent, st.muted, st.ink, st.link)
    r = random.Random(151)
    y = h - 4 * s
    for k in range(4):                                    # a stack, bottom left
        bw, bh = (78 - 9 * k + 8 * r.random()) * s, (11 + 4 * r.random()) * s
        x = (8 + 6 * r.random()) * s
        y -= bh
        book = QPainterPath()
        book.addRoundedRect(QRectF(x, y, bw, bh), 2 * s, 2 * s)
        p.fillPath(book, c(cols[k], 0.42))
        p.fillRect(QRectF(x + bw - 6 * s, y + 2 * s, 4 * s, bh - 4 * s), c(st.paper, 0.9))
        for lx in (x + 8 * s, x + 12 * s):
            p.fillRect(QRectF(lx, y, 1.6 * s, bh), c(st.paper, 0.45))
    for k, ang in enumerate((-120, -90, -60, -105, -75)):  # a little plant on top
        p.save()
        p.translate(43 * s, y - 16 * s)
        p.rotate(ang)
        p.fillPath(_leaf((22 + 6 * (k % 2)) * s, 0.36), c("#5d8a4a", 0.42 + 0.08 * (k % 2)))
        p.restore()
    pot = QPainterPath(QPointF(30 * s, y))
    pot.lineTo(56 * s, y)
    pot.lineTo(52 * s, y - 18 * s)
    pot.lineTo(34 * s, y - 18 * s)
    pot.closeSubpath()
    p.fillPath(pot, c(st.accent_dark, 0.5))
    x = w - 12 * s                                        # standing books, bottom right
    for k in range(5):
        bw, bh = (10 + 5 * r.random()) * s, (52 + 26 * r.random()) * s
        x -= bw + 1.5 * s
        p.save()
        if k == 4:
            p.translate(x + bw, h)
            p.rotate(-14)
            p.translate(-(x + bw), -h)
        p.fillRect(QRectF(x, h - bh, bw, bh), c(cols[(k + 2) % 5], 0.4))
        p.fillRect(QRectF(x, h - bh + 8 * s, bw, 2 * s), c(st.paper, 0.5))
        p.fillRect(QRectF(x, h - 12 * s, bw, 2 * s), c(st.paper, 0.5))
        p.restore()


def _rain(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    _wash(p, w, h, c(st.muted, 0.14), c(st.muted, 0.02))
    for x, y, r in _scatter(w, h, 22 * s, 161, lambda e: 0.2 + 0.6 * e):
        ln = (10 + 12 * r.random()) * s
        _stroke(p, _line(x, y, x - ln * 0.25, y + ln), c(st.muted, 0.16 + 0.12 * r.random()), 1.1 * s)
    for x, y, r in _scatter(w, h * 0.85, 48 * s, 162, lambda e: 0.05 + 0.7 * e ** 2):
        rad = (2.5 + 3.5 * r.random()) * s
        if r.random() < 0.4:
            trail = QPainterPath(QPointF(x, y - rad * 2))
            trail.quadTo(x + 2 * s, y - rad * 6, x - s, y - rad * 10)
            _stroke(p, trail, c(st.accent_dark, 0.15), rad * 0.5)
        _shiny_drop(p, x, y, rad, c(st.accent_dark, 0.2))
    ux, uy = 46 * s, h - 54 * s                           # an umbrella, bottom left
    canopy = QPainterPath(QPointF(ux - 34 * s, uy))
    canopy.arcTo(QRectF(ux - 34 * s, uy - 28 * s, 68 * s, 56 * s), 180, -180)
    for k in range(4, 0, -1):
        canopy.quadTo(ux - 34 * s + (k - 0.5) * 17 * s, uy - 6 * s, ux - 34 * s + (k - 1) * 17 * s, uy)
    canopy.closeSubpath()
    p.fillPath(canopy, c(st.accent, 0.5))
    handle = QPainterPath(QPointF(ux, uy - 28 * s))
    handle.lineTo(ux, uy + 30 * s)
    handle.quadTo(ux, uy + 38 * s, ux + 7 * s, uy + 38 * s)
    handle.quadTo(ux + 12 * s, uy + 38 * s, ux + 12 * s, uy + 32 * s)
    _stroke(p, handle, c(st.ink, 0.45), 2.2 * s)
    p.setBrush(Qt.BrushStyle.NoBrush)
    for i in range(3):
        p.setPen(QPen(c(st.muted, 0.3 - 0.07 * i), 1.2 * s))
        p.drawEllipse(QPointF(w * 0.72, h - 12 * s), (10 + 12 * i) * s, (3 + 3.5 * i) * s)


_GLYPHS = "01<>{}[]#$%&*+=/\\|;:"


def _coderain(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    f = QFont("Consolas")
    f.setPixelSize(max(7, int(10 * s)))
    f.setBold(True)
    p.setFont(f)
    col_w, row_h = 11 * s, 12 * s
    for i in range(int(w / col_w) + 1):
        x = i * col_w + 2 * s
        r = random.Random(171 + i)
        if r.random() > 0.1 + 0.9 * (abs(x - w / 2) / max(1.0, w / 2)) ** 1.6:
            continue
        for _k in range(1 + (r.random() < 0.5)):
            length, head = r.randint(5, 16), r.uniform(0.1, 1.1) * h
            for k in range(length):
                y = head - k * row_h
                if -row_h < y < h + row_h:
                    p.setPen(c(st.text if k == 0 else st.accent, 0.75 if k == 0 else 0.45 * (1 - k / length) + 0.06))
                    p.drawText(QPointF(x, y), r.choice(_GLYPHS))
    _vignette(p, w, h, c)


def _radar(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    cx, cy, rad = w - 22 * s, h - 22 * s, 150 * s
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(c(st.accent, 0.24), 1.2 * s))
    for k in range(1, 5):
        p.drawEllipse(QPointF(cx, cy), rad * k / 4, rad * k / 4)
    for a in range(90, 181, 30):
        _stroke(p, _line(cx, cy, cx + rad * math.cos(math.radians(a)), cy - rad * math.sin(math.radians(a))),
                c(st.accent, 0.14), 1.0 * s)
    sweep = QPainterPath(QPointF(cx, cy))
    sweep.arcTo(QRectF(cx - rad, cy - rad, 2 * rad, 2 * rad), 112, 34)
    sweep.closeSubpath()
    cone = QConicalGradient(QPointF(cx, cy), 112)
    cone.setColorAt(0, c(st.accent, 0.5))
    cone.setColorAt(34 / 360, c(st.accent, 0.0, 0))
    cone.setColorAt(1, c(st.accent, 0.5))
    p.fillPath(sweep, cone)
    _stroke(p, _line(cx, cy, cx + rad * math.cos(math.radians(146)), cy - rad * math.sin(math.radians(146))),
            c(st.accent, 0.7), 1.6 * s)
    p.setPen(Qt.PenStyle.NoPen)
    for a, d in ((125, 0.62), (150, 0.4), (100, 0.85), (170, 0.78)):
        bx, by = cx + rad * d * math.cos(math.radians(a)), cy - rad * d * math.sin(math.radians(a))
        p.setBrush(c(st.accent, 0.25))
        p.drawEllipse(QPointF(bx, by), 5 * s, 5 * s)
        p.setBrush(c(st.text, 0.8))
        p.drawEllipse(QPointF(bx, by), 2 * s, 2 * s)
    box = QRectF(10 * s, 12 * s, 110 * s, 40 * s)
    p.setPen(QPen(c(st.accent, 0.2), 1.0 * s))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawRect(box)
    wave = QPainterPath(QPointF(box.left(), box.center().y()))
    for i in range(1, 61):
        wave.lineTo(box.left() + box.width() * i / 60,
                    box.center().y() - 12 * s * math.sin(i / 60 * 4 * math.pi) * math.exp(-i / 90))
    _stroke(p, wave, c(st.accent, 0.5), 1.4 * s)
    _vignette(p, w, h, c)


_CLOUD = ("..XXX....", ".XXXXX.XX", "XXXXXXXXX")
_TREE = ("..X..", ".XXX.", "XXXXX", ".XXX.", "XXXXX", "..X..")
_QBLOCK = ("XXXXXXXX", "X..XX..X", "X.X..X.X", "X...X..X", "X..X...X", "X......X", "X..X...X", "XXXXXXXX")
_COIN = (".XX.", "X..X", "X..X", ".XX.")


def _pixelhills(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    px = 4 * s
    sun = c(st.accent, 0.45)
    for j in range(-5, 6):
        for i in range(-5, 6):
            if i * i + j * j <= 26:
                p.fillRect(QRectF(w - 40 * s + i * px, 38 * s + j * px, px + 0.5, px + 0.5), sun)
    cloud = c(st.text, 0.25) if c.dark else c("#f4f8de", 0.9)
    for x, y in ((14 * s, 26 * s), (w * 0.42, 14 * s), (w - 120 * s, 70 * s)):
        _pixels(p, _CLOUD, x, y, px, cloud)
    for base, amp, ln, ph, t in ((52, 22, 70, 1.0, 0.3), (24, 12, 44, 2.5, 0.5)):
        x = 0.0
        while x < w:
            e = abs(x - w / 2) / max(1.0, w / 2)
            top = math.floor((h - (base + amp * math.sin(x / (ln * s) + ph)) * s * (0.7 + 0.5 * e)) / px) * px
            p.fillRect(QRectF(x, top, px + 0.5, h - top + 1), c(st.accent_dark, t))
            x += px
    for x in (18 * s, w - 64 * s, w - 40 * s):
        _pixels(p, _TREE, x, h - 70 * s, px * 0.9, c(st.ink, 0.42))


def _level(p: QPainter, w: float, h: float, s: float, c: _Pal) -> None:
    st = c.st
    px = 3 * s
    cloud = c(st.text, 0.25) if c.dark else c("#f4f8de", 0.9)
    _pixels(p, _CLOUD, 16 * s, 20 * s, px, cloud)
    _pixels(p, _CLOUD, w * 0.5, 34 * s, px, cloud)
    ground, mortar, ink = c(st.accent_dark, 0.45), c(st.ink, 0.35), c(st.ink, 0.5)
    p.fillRect(QRectF(0, h - 24 * s, w, 24 * s), ground)
    for row, y in enumerate((h - 24 * s, h - 12 * s)):
        p.fillRect(QRectF(0, y, w, 1.5 * s), mortar)
        x = 8 * s if row % 2 else 0.0
        while x < w:
            p.fillRect(QRectF(x, y, 1.5 * s, 12 * s), mortar)
            x += 16 * s
    for rect in (QRectF(w - 62 * s, h - 66 * s, 30 * s, 42 * s), QRectF(w - 66 * s, h - 76 * s, 38 * s, 12 * s)):
        p.fillRect(rect, ink)                               # a pipe
        p.fillRect(rect.adjusted(1.5 * s, 1.5 * s, -1.5 * s, -1.5 * s), c(st.accent, 0.6))
        p.fillRect(QRectF(rect.left() + 5 * s, rect.top() + 2 * s, 3 * s, rect.height() - 4 * s), c(st.paper, 0.6))
    p.fillRect(QRectF(w - 52 * s, 34 * s, 8 * px, 8 * px), c(st.accent, 0.4))   # a ? block
    _pixels(p, _QBLOCK, w - 52 * s, 34 * s, px, ink)
    for k in range(3):                                      # bricks floating top left
        bx = 14 * s + k * 17 * s
        p.fillRect(QRectF(bx, 70 * s, 16 * s, 12 * s), ground)
        p.fillRect(QRectF(bx, 70 * s, 16 * s, 1.5 * s), mortar)
        p.fillRect(QRectF(bx + 15 * s, 70 * s, 1.5 * s, 12 * s), mortar)
    for k in range(4):
        _pixels(p, _COIN, w - 132 * s + k * 18 * s, h - 60 * s - 14 * s * math.sin(k / 3 * math.pi), px,
                c(st.ink, 0.45))
    _pixels(p, _CAT, 20 * s, h - 24 * s - 7 * px, px, c(st.ink, 0.5))


Painter = Callable[[QPainter, float, float, float, _Pal], None]
ARTS: dict[str, tuple[str, Painter]] = {
    "paws": ("Paw prints", _paws), "yarn": ("Yarn balls", _yarn), "peek": ("Peekaboo cat", _peek),
    "waves": ("Soft waves", _waves), "dots": ("Dot grid", _dots), "shapes": ("Pastel shapes", _shapes),
    "glass": ("Glass", _glass), "hexes": ("Hexagons", _hexes), "glow": ("Neon glow", _glow),
    "night": ("Night sky", _night), "aurora": ("Aurora", _aurora), "city": ("Night city", _city),
    "leaves": ("Mint leaves", _leaves), "monstera": ("Monstera", _monstera), "dew": ("Dewdrops", _dew),
    "sakura": ("Cherry blossoms", _sakura), "fuji": ("Mount Fuji", _fuji), "lanterns": ("Lanterns", _lanterns),
    "ocean": ("Ocean waves", _ocean), "reef": ("Under the sea", _reef), "beach": ("Beach day", _beach),
    "coffee": ("Coffee time", _coffee), "books": ("Book nook", _books), "rain": ("Rainy day", _rain),
    "terminal": ("Terminal", _terminal), "coderain": ("Code rain", _coderain), "radar": ("Radar", _radar),
    "meadow": ("Meadow", _meadow), "pixelhills": ("Pixel hills", _pixelhills), "level": ("8-bit level", _level)}
# every style's pictures (the menu's categories) - the first is the style's own
STYLE_ARTS: dict[str, tuple[str, ...]] = {
    "catchat": ("paws", "yarn", "peek"), "modern_white": ("waves", "dots", "shapes"),
    "modern_black": ("glass", "hexes", "glow"), "midnight": ("night", "aurora", "city"),
    "mint": ("leaves", "monstera", "dew"), "sakura": ("sakura", "fuji", "lanterns"),
    "ocean": ("ocean", "reef", "beach"), "cozy": ("coffee", "books", "rain"),
    "retro": ("terminal", "coderain", "radar"), "pocket": ("meadow", "pixelhills", "level")}
STYLE_ART = {style: arts[0] for style, arts in STYLE_ARTS.items()}
HOME_STYLE = {art: style for style, arts in STYLE_ARTS.items() for art in arts}


def _palette(key: str, strength: str) -> _Pal:
    """A picture keeps its own colours (cherry blossoms stay pink, the ocean blue) on the chat's colour - the
    pictures of the style that is on follow it as it is set (its accent colour too)."""
    st = theme.current()
    home = HOME_STYLE.get(key)
    if home is not None and home != theme.choice("style"):
        st = replace(theme.STYLES[home], field=st.field)
    return _Pal(st, STRENGTHS.get(strength, 1.0))


# ---------------------------------------------------------------- the user's own pictures
def own_dir() -> Path:
    return paths.data_dir() / "backgrounds"


def list_own() -> list[str]:
    """The user's own pictures, newest first (file names)."""
    d = own_dir()
    try:
        files = [f for f in d.iterdir() if f.is_file() and f.suffix.lower() in (".jpg", ".png")]
    except OSError:
        return []
    return [f.name for f in sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)]


def own_label(name: str) -> str:
    """'my-holiday-1a2b3c.jpg' -> 'my holiday'."""
    stem = re.sub(r"-[0-9a-f]{6}$", "", Path(name).stem)
    return (stem.replace("_", " ").replace("-", " ").strip() or "My picture")[:28]


def add_own(src: str | Path) -> str:
    """Keep a copy of a picture as a chat background (at most ``MAX_SIDE`` pixels): its file name."""
    src = Path(src)
    reader = QImageReader(str(src))
    reader.setAutoTransform(True)                     # (photos: turned the way the camera held them)
    size = reader.size()
    if not reader.canRead() or not size.isValid() or size.isEmpty():
        raise BackdropError(f"{src.name} isn't a picture I can read")
    if size.width() * size.height() > MAX_PIXELS:
        raise BackdropError(f"{src.name} is too big ({size.width()}×{size.height()} pixels)")
    if max(size.width(), size.height()) > MAX_SIDE:
        size.scale(MAX_SIDE, MAX_SIDE, Qt.AspectRatioMode.KeepAspectRatio)
        reader.setScaledSize(size)
    img = reader.read()
    if img.isNull():
        raise BackdropError(f"{src.name} can't be read ({reader.errorString()})")
    d = own_dir()
    d.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^\w-]+", "-", src.stem).strip("-")[:40] or "picture"
    alpha = img.hasAlphaChannel()
    try:
        st = src.stat()
        ident = f"{src.resolve()}|{st.st_size}|{st.st_mtime_ns}"
    except OSError:
        ident = str(src)
    name = f"{stem}-{hashlib.sha1(ident.encode('utf-8')).hexdigest()[:6]}.{'png' if alpha else 'jpg'}"
    out = d / name
    if not (img if alpha else img.convertToFormat(QImage.Format.Format_RGB32)).save(str(out), None if alpha else "JPG",
                                                                                   -1 if alpha else 90):
        raise BackdropError(f"couldn't keep a copy of {src.name}")
    out.touch()                                       # (the newest: first in the list)
    for old in list_own()[MAX_OWN:]:
        remove_own(old)
    return name


def remove_own(name: str) -> None:
    f = own_dir() / Path(name).name
    try:
        f.unlink(missing_ok=True)
    except OSError:
        pass
    _OWN_CACHE.pop(f.name, None)


_OWN_CACHE: dict[str, tuple[float, QImage]] = {}


def _own_image(name: str) -> QImage | None:
    f = own_dir() / Path(name).name
    try:
        mtime = f.stat().st_mtime
    except OSError:
        return None
    hit = _OWN_CACHE.get(f.name)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    img = QImage(str(f))
    if img.isNull():
        return None
    if len(_OWN_CACHE) > 3:
        _OWN_CACHE.clear()
    _OWN_CACHE[f.name] = (mtime, img)
    return img


# ---------------------------------------------------------------- drawing
def normalize(choice: str) -> str:
    """A saved choice that still works: 'style', 'none', an art, or 'own:<file>' (a missing picture: 'style')."""
    if choice in ("style", "none") or choice in ARTS:
        return choice
    if choice.startswith("own:") and (own_dir() / Path(choice[4:]).name).is_file():
        return choice
    return "style"


def resolve(choice: str, style: str | None = None) -> str:
    """What is drawn: 'none', an art's key or 'own:<file>'."""
    choice = normalize(choice)
    if choice == "style":
        return STYLE_ART.get(style or theme.choice("style"), "paws")
    return choice


def name(choice: str) -> str:
    if choice in ARTS:
        return ARTS[choice][0]
    if choice.startswith("own:"):
        return own_label(choice[4:])
    return {"none": "None", "style": "Style's own"}.get(choice, choice)


def render(key: str, w: int, h: int, strength: str = "normal", dpr: float = 1.0, view: tuple[float, float] | None
           = None) -> QImage:
    """The background ``key`` ('none', an art, 'own:<file>') at ``w`` x ``h`` device pixels, in the current style.
    ``view``: draw it as if it were that big (logical pixels) and scale it down (previews)."""
    st = theme.current()
    img = QImage(max(1, round(w * dpr)), max(1, round(h * dpr)), QImage.Format.Format_ARGB32_Premultiplied)
    img.setDevicePixelRatio(dpr)
    img.fill(QColor(st.field))
    if key == "none":
        return img
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    vw, vh = view if view is not None else (float(w), float(h))
    if view is not None:
        p.scale(w / vw, h / vh)
    if key.startswith("own:"):
        pic = _own_image(key[4:])
        if pic is not None:
            scale = max(vw / pic.width(), vh / pic.height())
            pw, ph = pic.width() * scale, pic.height() * scale
            p.drawImage(QRectF((vw - pw) / 2, (vh - ph) / 2, pw, ph), pic)
            veil = QColor(st.field)
            veil.setAlphaF(VEILS.get(strength, VEILS["normal"]))
            p.fillRect(QRectF(0, 0, vw, vh), veil)
    else:
        art = ARTS.get(key)
        if art is not None:
            s = max(0.75, min(2.4, min(vw, vh) / 300.0))
            art[1](p, vw, vh, s, _palette(key, strength))
    p.end()
    return img


_THUMBS: dict[tuple, QPixmap] = {}
THUMBS_KEPT = 200


def thumbnail(key: str, w: int, h: int, strength: str = "normal") -> QPixmap:
    """A little preview for the menu (framed in the style's ink)."""
    ck = (key, w, h, strength, theme.current())
    hit = _THUMBS.get(ck)
    if hit is not None:
        return hit
    img = render(key, w, h, strength, view=(170.0, 170.0 * h / max(1, w)))
    p = QPainter(img)
    p.setPen(QPen(QColor(theme.current().ink), 1))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawRect(QRectF(0.5, 0.5, w - 1, h - 1))
    p.end()
    pm = QPixmap.fromImage(img)
    if len(_THUMBS) > THUMBS_KEPT:
        _THUMBS.clear()
    _THUMBS[ck] = pm
    return pm


class Backdrop:
    """The chat's background as it is chosen: ``pixmap`` gives it at a size (drawn once per size and look)."""

    def __init__(self) -> None:
        self.choice = "style"
        self.strength = "normal"
        self._cache: tuple[tuple, QPixmap] | None = None

    def set(self, choice: str, strength: str) -> None:
        self.choice = normalize(choice or "style")
        self.strength = strength if strength in STRENGTHS else "normal"
        self._cache = None

    @property
    def key(self) -> str:
        return resolve(self.choice)

    @property
    def active(self) -> bool:
        return self.key != "none"

    def pixmap(self, w: int, h: int, dpr: float = 1.0) -> QPixmap | None:
        key = self.key
        if key == "none" or w < 2 or h < 2:
            return None
        ck = (key, w, h, dpr, self.strength, theme.current())
        if self._cache is not None and self._cache[0] == ck:
            return self._cache[1]
        pm = QPixmap.fromImage(render(key, w, h, self.strength, dpr))
        self._cache = (ck, pm)
        return pm
