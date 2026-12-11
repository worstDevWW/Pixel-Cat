"""Settings -> Phone -> Connect a phone: the window with the QR codes.

Left: the phone app - saved for a USB cable (the safe way), or, if the user chooses it, downloaded by the phone's
browser over the Wi-Fi from this PC (plain HTTP - the window says so; only while this window is open).  Right: the
pairing code (one-time, ten minutes, a new one after each try).  A phone that scanned it asks to pair; the user
allows it here (ALLOW / NO) - nothing is paired without that.
"""
from __future__ import annotations

import html
import shutil
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPaintEvent, QPixmap
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from ..sprites.library import SpriteLibrary
from . import theme
from .geometry import Rect, phys_to_qt, place_near


def qr_pixmap(text: str, module: int) -> QPixmap:
    """A QR code, drawn pixel by pixel (dark on white, with its quiet zone)."""
    import segno

    q = segno.make(text, error="m", micro=False)
    rows = [list(r) for r in q.matrix_iter(scale=1, border=3)]
    n = len(rows)
    img = QImage(n, n, QImage.Format.Format_RGB32)
    img.fill(QColor("#ffffff"))
    dark = QColor("#111114").rgb()
    for y, row in enumerate(rows):
        for x, v in enumerate(row):
            if v:
                img.setPixel(x, y, dark)
    return QPixmap.fromImage(img.scaled(n * module, n * module, Qt.AspectRatioMode.IgnoreAspectRatio,
                                        Qt.TransformationMode.FastTransformation))


class PhoneWindow(QWidget):
    closed = Signal()

    def __init__(self, sprites: SpriteLibrary, link: Any, apk: Path | None, firewall: Callable[[], None]) -> None:
        super().__init__(None)
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
                            | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.NoDropShadowWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setWindowTitle("Pixel Cat - Connect a phone")
        self.sprites = sprites
        self.link = link
        self.apk = apk
        self.u = 2
        self._asking: list[tuple[str, str, str]] = []
        self._uri = ""
        self._apk_url: str | None = None
        self._drag = None

        self.app_head = QLabel()
        self.app_qr = QLabel()
        self.app_qr.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.app_text = QLabel()
        self.app_text.setWordWrap(True)
        self.save_btn = QPushButton("SAVE THE APP…")
        self.save_btn.setObjectName("noBtn")
        self.save_btn.clicked.connect(self._save_apk)
        self.wifi_btn = QPushButton("DOWNLOAD OVER WI-FI…")
        self.wifi_btn.setObjectName("noBtn")
        self.wifi_btn.clicked.connect(self._wifi_download)
        self._wifi = False                       # the user chose the Wi-Fi download (plain HTTP - said so)
        self.pair_head = QLabel()
        self.pair_qr = QLabel()
        self.pair_qr.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pair_text = QLabel()
        self.pair_text.setWordWrap(True)
        self.pair_text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.RichText)
        self.allow_btn = QPushButton("ALLOW")
        self.deny_btn = QPushButton("NO")
        self.deny_btn.setObjectName("noBtn")
        self.allow_btn.clicked.connect(lambda: self._answer(True))
        self.deny_btn.clicked.connect(lambda: self._answer(False))
        self.fw = QLabel()
        self.fw.setWordWrap(True)
        self.fw.setTextFormat(Qt.TextFormat.RichText)
        self.fw.linkActivated.connect(lambda _l: firewall())
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.close_btn = QPushButton("CLOSE")
        self.close_btn.clicked.connect(self.close)

        left = QVBoxLayout()
        for w in (self.app_head, self.app_qr, self.app_text):
            left.addWidget(w)
        left.addWidget(self.save_btn, 0, Qt.AlignmentFlag.AlignLeft)
        left.addWidget(self.wifi_btn, 0, Qt.AlignmentFlag.AlignLeft)
        left.addStretch(1)
        right = QVBoxLayout()
        for w in (self.pair_head, self.pair_qr, self.pair_text):
            right.addWidget(w)
        right.addStretch(1)
        cols = QHBoxLayout()
        cols.addLayout(left, 1)
        cols.addLayout(right, 1)
        ask = QHBoxLayout()
        ask.addWidget(self.status, 1)
        ask.addWidget(self.allow_btn)
        ask.addWidget(self.deny_btn)
        bottom = QHBoxLayout()
        bottom.addWidget(self.note, 1)
        bottom.addWidget(self.close_btn, 0, Qt.AlignmentFlag.AlignBottom)
        self.lay = QVBoxLayout(self)
        self.lay.addLayout(cols)
        self.lay.addLayout(ask)
        self.lay.addWidget(self.fw)
        self.lay.addLayout(bottom)
        self.fw.hide()
        self._timer = QTimer(self)                # the code runs out after ten minutes: a new one
        self._timer.setInterval(30_000)
        self._timer.timeout.connect(self.refresh)
        link.changed.connect(self._show_status)

    # ------------------------------------------------------------------ showing
    def show_near(self, avoid: Rect, work: Rect, u: int, dpi: int) -> None:
        self.u = u = max(1, u)
        px = theme.font_px_for_dpi(dpi, 10)
        st = theme.current()
        self.setStyleSheet(theme.chat_stylesheet(max(1, u // 2 + u % 2), px)
                           + f"QLabel {{ color:{st.text}; font-family:'Segoe UI'; font-size:{px}px; }}")
        self.lay.setContentsMargins(7 * u, 16 * u, 8 * u, 7 * u)
        self.lay.setSpacing(4 * u)
        self.setFixedWidth(300 * u)
        self.refresh()
        self.adjustSize()
        x, y = place_near(avoid, (self.width(), self.height()), work, gap=6 * u)
        self.move(phys_to_qt(x, y))
        self.show()
        self.raise_()
        self.activateWindow()
        self._timer.start()

    def refresh(self) -> None:
        u = self.u
        st = theme.current()
        mod = max(2, u + 1)
        self.app_head.setText("<b>1. Get the app on your phone</b>")
        self.pair_head.setText("<b>2. Pair your phone</b>")
        if self._wifi and self._apk_url is None and self.apk is not None:
            self._apk_url = self.link.apk_url()
        if self.apk is None:
            self.app_qr.clear()
            self.app_text.setText("The phone app isn't part of this Pixel Cat - get <b>PixelCat-Android.apk</b> "
                                  "from the same place you got Pixel Cat.")
        elif self._apk_url:
            self.app_qr.setPixmap(qr_pixmap(self._apk_url, mod))
            self.app_text.setText("Scan this with the phone's camera and install <b>PixelCat.apk</b> (Android asks "
                                  "to allow installing apps from your browser - say yes once). It comes over this "
                                  "Wi-Fi <b>unencrypted</b>: only do this on a Wi-Fi you trust.")
        else:
            self.app_qr.clear()
            self.app_text.setText("The safest way: <b>save the app</b> and copy it to your phone with a USB cable, "
                                  "then open it there. Or download it over this Wi-Fi - only on a Wi-Fi you trust: "
                                  "the download isn't encrypted, so someone else on the network could swap the file.")
        self.save_btn.setVisible(self.apk is not None)
        self.wifi_btn.setVisible(self.apk is not None and not self._apk_url)
        if self.link.running:
            self._uri = self.link.pair_uri()
            self.pair_qr.setPixmap(qr_pixmap(self._uri, max(2, u)))
            self.pair_text.setText("Open <b>Pixel Cat</b> on the phone, tap <b>PAIR WITH A PC</b> and scan this. "
                                   "The code works once and for ten minutes.")
        else:
            self.pair_qr.clear()
            self.pair_text.setText(f"😿 The phone link can't start: {html.escape(self.link.error or 'unknown')}.")
        self.note.setText("Your phone and this PC must be on the same Wi-Fi (or the same VPN). If Windows calls this "
                          "network Public, set it to Private (Windows Settings → Network).")
        self.note.setStyleSheet(f"color:{st.muted};")
        self._show_status()

    def set_firewall(self, missing: bool | None) -> None:
        st = theme.current()
        if missing:
            self.fw.setText(f'🧱 Windows\' firewall may block your phone. <a href="fw" style="color:{st.link}">'
                            "Let it through…</a> (needs admin rights once)")
            self.fw.show()
        else:
            self.fw.hide()
        self.adjustSize()

    def _show_status(self) -> None:
        if self._asking:
            _sid, name, peer = self._asking[0]
            self.status.setText(f"📱 <b>{html.escape(name)}</b> ({html.escape(peer)}) wants to connect to this PC. "
                                "Allow it? It can then use the chat - like you, here.")
            self.allow_btn.show()
            self.deny_btn.show()
        else:
            names = self.link.connected()
            self.status.setText(("✔ Connected: <b>" + html.escape(", ".join(names)) + "</b> - you can close this.")
                                if names else "Waiting for your phone…")
            self.allow_btn.hide()
            self.deny_btn.hide()

    # ------------------------------------------------------------------ the phone wants to pair
    def ask(self, sid: str, name: str, peer: str) -> None:
        self._asking.append((sid, name, peer))
        self.refresh()                            # (the code was used: a new one)
        self.raise_()
        self.activateWindow()

    def drop(self, sid: str) -> None:
        """A phone that asked went away: its question goes."""
        before = len(self._asking)
        self._asking = [a for a in self._asking if a[0] != sid]
        if len(self._asking) != before:
            self._show_status()

    def _answer(self, ok: bool) -> None:
        if not self._asking:
            return
        sid, _name, _peer = self._asking.pop(0)
        self.link.allow(sid, ok)
        self._show_status()

    def allow_first(self, ok: bool = True) -> bool:
        """(Tests.)  Answer the first phone that asks."""
        if not self._asking:
            return False
        self._answer(ok)
        return True

    # ------------------------------------------------------------------ the rest
    def _wifi_download(self) -> None:
        """The user chose the Wi-Fi download: the app's QR code (served only from now, only while this is open)."""
        self._wifi = True
        self.refresh()
        self.adjustSize()

    def _save_apk(self) -> None:
        if self.apk is None:
            return
        start = str(Path.home() / "Downloads" / "PixelCat-Android.apk")
        dest = QFileDialog.getSaveFileName(self, "Save the phone app", start, "Android app (*.apk)")[0]
        if dest:
            try:
                shutil.copy2(self.apk, dest)
                self.app_text.setText(f"Saved to {html.escape(dest)} - copy it to your phone and open it there.")
            except OSError as exc:
                self.app_text.setText(f"Couldn't save it there: {html.escape(exc.strerror or str(exc))}")

    def mousePressEvent(self, e) -> None:  # type: ignore[no-untyped-def]  # noqa: N802
        if e.position().y() <= 14 * self.u:
            self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e) -> None:  # type: ignore[no-untyped-def]  # noqa: N802
        if self._drag is not None:
            self.move(e.globalPosition().toPoint() - self._drag)

    def mouseReleaseEvent(self, _e) -> None:  # type: ignore[no-untyped-def]  # noqa: N802
        self._drag = None

    def closeEvent(self, e) -> None:  # type: ignore[no-untyped-def]  # noqa: N802
        self._timer.stop()
        for sid, _n, _p in self._asking:
            self.link.allow(sid, False)
        self._asking = []
        try:
            self.link.changed.disconnect(self._show_status)
        except (RuntimeError, TypeError):
            pass
        super().closeEvent(e)
        self.closed.emit()

    def paintEvent(self, _e: QPaintEvent) -> None:
        p = QPainter(self)
        theme.draw_pixel_panel(p, self.rect(), self.u)
        theme.draw_title_bar(p, self.width(), self.u, "CONNECT A PHONE", self.sprites.face_icon(9 * self.u))
        p.end()
