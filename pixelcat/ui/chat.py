"""The chat window, in the cat's style - like the chat apps of the big AIs.

A small app window of its own (taskbar button, Alt+Tab): it opens next to the cat, minimizes,
resizes at its edges and goes fullscreen (the conversation then stays a readable column in the
middle).  Top left, the hamburger opens the menu with the settings, next to it the chat history; top right:
new chat, minimize, fullscreen, close.  At the bottom the composer: a message box that grows with the
text (Enter sends, Shift+Enter starts a new line), files and pictures (the + button, drag and
drop, paste), auto mode, background mode and work mode (a workspace folder - its bar sits above
the message box), the AI model and SEND / STOP.  Wide (fullscreen), the free space left and right
holds the side panels (sidepanels.py): the workspace's files on the left; the music that plays and
the AI models' usage on the right.

Networking happens elsewhere (worker thread); this widget only renders text, collects input
and shows confirmation cards for tool calls that change things.
"""
from __future__ import annotations

import html
import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import quote, unquote

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (QCloseEvent, QColor, QDragEnterEvent, QDropEvent, QGuiApplication, QIcon, QImage, QKeyEvent,
                           QKeySequence, QMouseEvent, QPainter, QPaintEvent, QPixmap, QShortcut, QTextCursor,
                           QTextDocument)
from PySide6.QtWidgets import (QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QPushButton,
                               QTextBrowser, QToolTip, QVBoxLayout, QWidget)

from .. import naming
from ..desktop import win32
from ..sprites.library import SpriteLibrary
from . import theme
from .attachments import MAX_FILES, AttachError, Attachment, from_image, read_file
from .backdrops import Backdrop
from .geometry import Rect, phys_to_qt, place_near
from .sidepanels import FilesPanel, MusicPanel, TodoPanel, UsagePanel


@dataclass
class Msg:
    role: str      # user | cat | info | error | event (something a watch saw)
    text: str


_CODE_RE = re.compile(r"```[ \t]*([\w+#.-]*)[ \t]*\n?(.*?)```", re.S)


def md_to_html(text: str, small_px: int = 11) -> str:
    """Tiny, safe markdown subset: code blocks, inline code, bold, bullets."""
    st = theme.current()
    parts: list[str] = []
    pos = 0
    for m in _CODE_RE.finditer(text):
        parts.append(_inline(text[pos:m.start()]))
        code = html.escape(m.group(2).rstrip("\n"))
        lang = html.escape(m.group(1))
        label = f'<div style="color:{st.accent};font-size:{small_px}px">{lang}</div>' if lang else ""
        parts.append(f'<table width="100%" cellpadding="6" cellspacing="0"><tr><td bgcolor="{st.code_bg}">{label}'
                     f'<pre style="color:{st.code_fg};font-family:Consolas,monospace;margin:0">{code}</pre></td></tr></table>')
        pos = m.end()
    tail = text[pos:]
    if tail.count("```") % 2 == 1:  # unterminated block while streaming
        i = tail.index("```")
        parts.append(_inline(tail[:i]))
        code = html.escape(tail[i + 3:].split("\n", 1)[-1])
        parts.append(f'<table width="100%" cellpadding="6" cellspacing="0"><tr><td bgcolor="{st.code_bg}">'
                     f'<pre style="color:{st.code_fg};font-family:Consolas,monospace;margin:0">{code}</pre></td></tr></table>')
    else:
        parts.append(_inline(tail))
    return "".join(parts)


def _inline(t: str) -> str:
    t = html.escape(t)
    st = theme.current()
    t = re.sub(r"`([^`\n]+)`", rf'<code style="background:{st.inline_code};font-family:Consolas,monospace">\1</code>', t)
    t = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"\[([^\]\n]{1,200})\]\((https?://[^\s()<>]+)\)",          # [title](https://...): a source
               rf'<a href="\2" style="color:{st.accent}">\1</a>', t)
    t = re.sub(r"(?m)^\s*[-*] ", "&nbsp;• ", t)
    return t.strip("\n").replace("\n", "<br>")


GREETING = "Mrrrow~ hi hooman! (=^･ω･^=) Ask me anything, or tell me to do a trick! ✨"
# in a new chat: ideas to start with (a click puts one into the message box)
SUGGESTIONS = ("What can you do?", "Open Notepad and write a packing list for a weekend trip",
               "Remind me at 17:00 to stretch", "Look at my screen and tell me what's there")
_PICK_FILTER = ("Pictures and text files (*.png *.jpg *.jpeg *.gif *.bmp *.webp *.txt *.md *.csv *.json *.log *.xml "
                "*.html *.htm *.yml *.yaml *.ini *.py *.js *.ts *.tsx *.jsx *.css *.java *.cs *.cpp *.c *.h *.go *.rs "
                "*.rb *.php *.sql *.sh *.ps1 *.bat *.docx);;All files (*)")

_CURSORS = {"l": Qt.CursorShape.SizeHorCursor, "r": Qt.CursorShape.SizeHorCursor,
            "t": Qt.CursorShape.SizeVerCursor, "b": Qt.CursorShape.SizeVerCursor,
            "tl": Qt.CursorShape.SizeFDiagCursor, "br": Qt.CursorShape.SizeFDiagCursor,
            "tr": Qt.CursorShape.SizeBDiagCursor, "bl": Qt.CursorShape.SizeBDiagCursor}
_PICTURE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg", ".ico"}
# never opened from a card: programs and anything Windows would run (they can still be shown, copied or saved)
RUN_EXT = {".exe", ".msi", ".msix", ".msixbundle", ".appx", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe", ".js",
           ".jse", ".wsf", ".wsh", ".hta", ".jar", ".dll", ".scr", ".com", ".pif", ".reg", ".lnk", ".url", ".cpl",
           ".msp", ".application", ".appref-ms", ".py", ".pyw", ".sh"}


def _size_text(n: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:,} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


class _Grip(QWidget):
    """An invisible strip along one edge of the chat: drag it to resize the window (near a
    corner, both ways).  Its own cursor, so the buttons inside never get a resize arrow."""

    def __init__(self, win: "ChatWindow", side: str) -> None:
        super().__init__(win)
        self.win, self.side = win, side
        self.setMouseTracking(True)
        self.setCursor(_CURSORS[side])
        self._start: tuple[str, QPoint, QRect] | None = None

    def _edges(self, e: QMouseEvent) -> str:
        return self.win._edges_at(self.mapTo(self.win, e.position().toPoint()), self.side)

    def mousePressEvent(self, e: QMouseEvent) -> None:
        if e.button() == Qt.MouseButton.LeftButton and not self.win.is_full:
            self._start = (self._edges(e), e.globalPosition().toPoint(), self.win.geometry())

    def mouseMoveEvent(self, e: QMouseEvent) -> None:
        if self._start is None:
            self.setCursor(_CURSORS[self._edges(e)])
        else:
            self.win._resize_by(*self._start, e.globalPosition().toPoint())

    def mouseReleaseEvent(self, _e: QMouseEvent) -> None:
        if self._start is not None:
            self._start = None
            self.win.layout_changed.emit()


class _Composer(QPlainTextEdit):
    """The message box: grows with the text (up to ``max_lines``), Enter sends, Shift+Enter starts
    a new line; files and pictures dropped or pasted on it are attached (plain text is pasted as
    plain text)."""

    submit = Signal()
    files_dropped = Signal(list)
    image_pasted = Signal(object)
    focus_changed = Signal(bool)

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("composerEdit")
        self.setTabChangesFocus(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.max_lines = 8
        self.document().documentLayout().documentSizeChanged.connect(lambda _s: self.fit())

    def text(self) -> str:
        return self.toPlainText()

    def setText(self, text: str) -> None:  # noqa: N802 - like QLineEdit
        self.setPlainText(text)
        self.moveCursor(QTextCursor.MoveOperation.End)

    def fit(self) -> None:
        """As tall as its text, from one line up to ``max_lines`` (then it scrolls)."""
        doc = self.document()
        lines = max(1, int(round(doc.size().height())))     # (in a plain text box: lines, wrapped ones too)
        shown = min(lines, self.max_lines)
        text_h, b = 0.0, doc.firstBlock()
        while b.isValid():                                 # (the real heights: an emoji makes a line taller)
            text_h += self.blockBoundingRect(b).height()
            b = b.next()
        text_h = max(text_h * shown / lines, float(shown * self.fontMetrics().lineSpacing()))
        h = (math.ceil(text_h) + int(2 * doc.documentMargin()) + 1     # (+1: else Qt thinks the last line is cut)
             + self.contentsMargins().top() + self.contentsMargins().bottom())
        if self.height() != h:
            self.setFixedHeight(h)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded if lines > self.max_lines
                                        else Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def keyPressEvent(self, e: QKeyEvent) -> None:
        if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if e.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self.insertPlainText("\n")              # (a real line break, not a soft one)
            else:
                self.submit.emit()
            return
        super().keyPressEvent(e)

    def canInsertFromMimeData(self, md) -> bool:  # type: ignore[no-untyped-def]  # noqa: N802
        return md.hasImage() or md.hasUrls() or super().canInsertFromMimeData(md)

    def insertFromMimeData(self, md) -> None:  # type: ignore[no-untyped-def]  # noqa: N802
        files = [u.toLocalFile() for u in md.urls() if u.isLocalFile()] if md.hasUrls() else []
        if files:
            self.files_dropped.emit(files)
        elif md.hasImage():
            self.image_pasted.emit(QImage(md.imageData()))
        elif md.hasText():
            self.insertPlainText(md.text())

    def focusInEvent(self, e) -> None:  # type: ignore[no-untyped-def]  # noqa: N802
        super().focusInEvent(e)
        self.focus_changed.emit(True)

    def focusOutEvent(self, e) -> None:  # type: ignore[no-untyped-def]  # noqa: N802
        super().focusOutEvent(e)
        self.focus_changed.emit(False)

    def changeEvent(self, e) -> None:  # type: ignore[no-untyped-def]  # noqa: N802
        super().changeEvent(e)
        if e.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self.fit()                              # (another size or style: another line height)


class _ChatView(QTextBrowser):
    """The messages, over the chat's background (Settings -> Chat background): the picture stays where it is
    while the text scrolls over it."""

    def __init__(self, backdrop: Backdrop) -> None:
        super().__init__()
        self.backdrop = backdrop

    def paintEvent(self, e: QPaintEvent) -> None:  # noqa: N802
        if self.backdrop.active:
            vp = self.viewport()
            pm = self.backdrop.pixmap(vp.width(), vp.height(), vp.devicePixelRatioF())
            if pm is not None:
                p = QPainter(vp)
                p.drawPixmap(0, 0, pm)
                p.end()
        super().paintEvent(e)

    def scrollContentsBy(self, dx: int, dy: int) -> None:  # noqa: N802
        if self.backdrop.active:
            self.viewport().update()          # (shifting the pixels would move the picture along with the text)
        else:
            super().scrollContentsBy(dx, dy)


class ChatWindow(QWidget):
    send_requested = Signal(str)            # the text (attachments: take_outgoing)
    stop_requested = Signal()
    model_menu_requested = Signal()         # the model button in the composer
    usage_requested = Signal()              # the usage button next to it: context and usage of the AI models
    usage_item = Signal(str)                # the side panel's usage list: a row that does something (its key)
    panels_changed = Signal(bool)           # the side panels came into view / went away (the chat got wide / narrow)
    menu_requested = Signal()               # the hamburger (top left): the menu with the settings
    new_chat_requested = Signal()
    auto_toggled = Signal()
    background_toggled = Signal()           # the Background chip: background mode on / off
    work_toggled = Signal()                 # the Work chip: work mode (a workspace folder) on / off
    workspace_change_requested = Signal()   # the workspace bar's "Change": another folder
    vm_action = Signal(str)                 # the VM bar: live / nolive / window / summary / stop
    watch_cancel_requested = Signal(int)
    layout_changed = Signal()               # the user resized it or switched fullscreen (to be saved)
    history_toggled = Signal()              # show / hide the saved chats (menu, Ctrl+H)
    history_open = Signal(str)              # a saved chat to reopen (its id)
    history_delete = Signal(str)
    history_delete_all = Signal()

    SIZE_U = (175.0, 225.0)                 # the usual size, in art pixels
    MIN_U = (150.0, 160.0)
    COLUMN_EM = 60                          # fullscreen: the conversation at most this many font sizes wide
    PANEL_MIN_EM, PANEL_MAX_EM = 16, 30     # the side panels' width (they show when both fit next to the column)
    _TIPS = {"menu": "Menu and settings", "history": "Chat history (Ctrl+H)", "unhistory": "Back to the chat (Ctrl+H)",
             "new": "New chat (Ctrl+N)", "min": "Minimize",
             "full": "Fullscreen (F11)", "unfull": "Back to the small window (F11)",
             "close": "Close - the chat stays in your chat history"}

    def __init__(self, sprites: SpriteLibrary) -> None:
        super().__init__(None)
        self.setObjectName("chatRoot")
        self.setWindowTitle(f"{naming.APP} Chat")
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.NoDropShadowWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAcceptDrops(True)
        self.setMouseTracking(True)
        self.sprites = sprites
        self.u = 2
        self.dpi = 96
        self.font_px = 13
        self.small_px = 11
        self._dpi_check = QTimer(self)
        self._dpi_check.setSingleShot(True)
        self._dpi_check.setInterval(0)
        self._dpi_check.timeout.connect(self._check_dpi)
        self.auto_mode = False
        self.background = False
        self.workspace: str | None = None                 # work mode: the chat's folder
        self.msgs: list[Msg] = [Msg("cat", GREETING)]
        self._drag: QPoint | None = None
        self._hover = ""                                  # the title bar button under the mouse
        self._size_u: tuple[float, float] = self.SIZE_U   # the user's size (in art pixels: follows DPI, Size)
        self._full = False                                # fills its screen's work area (frame kept)
        self._normal_pos: QPoint | None = None            # where it was before fullscreen
        self._grips: dict[str, _Grip] = {}
        self._busy = False
        self._confirm_cb: Callable[[bool], None] | None = None
        self._card_seq = 0                        # every card gets a number: an answer from the phone names its card
        self.confirm_info: dict | None = None     # the Yes/No card that waits: {id, text, always, yes} (for the phone)
        self.choice_info: dict | None = None      # the card with its own answers: {id, html, options}
        self._dirty = False
        self._shown: list[tuple[str, str]] = []   # messages currently in the view
        self._starts: list[int] = []              # where each of them starts in the document
        self._files: list[Attachment] = []        # attached to the message being written
        self._outgoing: list[Attachment] = []     # attached to the message just sent (take_outgoing)
        self._pick_dir = ""
        self._styled_hwnd = 0
        self._render_timer = QTimer(self)
        self._render_timer.setInterval(70)
        self._render_timer.timeout.connect(self._flush)

        self.backdrop = Backdrop()                # the picture behind the messages (Settings -> Chat background)
        self.view = _ChatView(self.backdrop)
        self.view.setOpenExternalLinks(False)
        self.view.setOpenLinks(False)
        self.view.anchorClicked.connect(self._open_link)
        self.view.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.confirm = QFrame()
        self.confirm_label = QLabel()
        self.confirm_label.setWordWrap(True)
        self.yes_btn = QPushButton("YES")
        self.always_btn = QPushButton("ALWAYS")
        self.always_btn.setToolTip("Yes, and don't ask again for this kind of action")
        self.no_btn = QPushButton("NO")
        self.no_btn.setObjectName("noBtn")
        self.yes_btn.clicked.connect(lambda: self._answer("yes"))
        self.always_btn.clicked.connect(lambda: self._answer("always"))
        self.no_btn.clicked.connect(lambda: self._answer("no"))
        cl = QVBoxLayout(self.confirm)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.addWidget(self.confirm_label)
        bl = QHBoxLayout()
        bl.addWidget(self.yes_btn)
        bl.addWidget(self.always_btn)
        bl.addWidget(self.no_btn)
        cl.addLayout(bl)
        self.confirm.hide()
        # a question with its own answers (the token limit: switch model / raise it / stop)
        self.choice = QFrame()
        self.choice_label = QLabel()
        self.choice_label.setWordWrap(True)
        self.choice_label.setTextFormat(Qt.TextFormat.RichText)
        self._choice_row = QHBoxLayout()
        chl = QVBoxLayout(self.choice)
        chl.setContentsMargins(0, 0, 0, 0)
        chl.addWidget(self.choice_label)
        chl.addLayout(self._choice_row)
        self.choice.hide()
        self._choice_cb: Callable[[str], None] | None = None
        self._choice_btns: list[QPushButton] = []
        # what the cat is waiting for in the background (wait_for), each with a stop link
        self.watch_bar = QLabel()
        self.watch_bar.setWordWrap(True)
        self.watch_bar.setTextFormat(Qt.TextFormat.RichText)
        self.watch_bar.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.watch_bar.linkActivated.connect(self._watch_link)
        self.watch_bar.hide()
        self._watch_items: list[tuple[int, str]] = []
        # the AI's state while it isn't ready ("Model is starting up, please wait…", downloads)
        self.model_bar = QLabel()
        self.model_bar.setWordWrap(True)
        self.model_bar.setTextFormat(Qt.TextFormat.RichText)
        self.model_bar.setOpenExternalLinks(True)
        self.model_bar.hide()
        # work mode: the chat's workspace folder (change it / back to chat)
        self.work_bar = QLabel()
        self.work_bar.setWordWrap(True)
        self.work_bar.setTextFormat(Qt.TextFormat.RichText)
        self.work_bar.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.work_bar.linkActivated.connect(self._work_link)
        self.work_bar.hide()
        # the cat's VM: its state with links, and its live picture (watch only - its window is for using it)
        self.vm_bar = QLabel()
        self.vm_bar.setWordWrap(True)
        self.vm_bar.setTextFormat(Qt.TextFormat.RichText)
        self.vm_bar.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.vm_bar.linkActivated.connect(self.vm_action.emit)
        self.vm_bar.hide()
        self.vm_view = QLabel()
        self.vm_view.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.vm_view.setToolTip("My VM, live - just to watch. To use it yourself: Open window (I wait while you do).")
        self.vm_view.hide()
        self._vm_pix: QPixmap | None = None
        self._vm_state: tuple[str, bool, bool] | None = None
        self._file_links: dict[str, str] = {}             # file cards: link key -> path
        self._file_keys: dict[str, str] = {}              # ...and path -> its key
        self._thumbs: dict[tuple, QImage] = {}            # ...pictures' previews, at the size shown
        # the composer: attached files, the message box, and its buttons
        self.composer = QFrame()
        self.composer.setObjectName("composer")
        self.files_row = QWidget()
        self._files_lay = QHBoxLayout(self.files_row)
        self._files_lay.setContentsMargins(0, 0, 0, 0)
        self.files_row.hide()
        self.input = _Composer()
        self.input.setPlaceholderText(self._placeholder())
        self.input.submit.connect(self._enter)
        self.input.files_dropped.connect(self.add_files)
        self.input.image_pasted.connect(self._paste_image)
        self.input.focus_changed.connect(self._composer_focus)
        self.attach_btn = QPushButton()          # + : add files and pictures
        self.attach_btn.setObjectName("toolBtn")
        self.attach_btn.setToolTip("Add files or pictures (you can also drop them here, or paste a picture)")
        self.attach_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.attach_btn.clicked.connect(self._pick_files)
        self.auto_btn = QPushButton("Auto")
        self.auto_btn.setObjectName("chipBtn")
        self.auto_btn.setCheckable(True)
        self.auto_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.auto_btn.setToolTip("Auto mode: I just do what you ask, without permission cards (admin rights and "
                                 "command lines still ask)")
        self.auto_btn.clicked.connect(lambda _c=False: self.auto_toggled.emit())
        self.bg_btn = QPushButton("Background")
        self.bg_btn.setObjectName("chipBtn")
        self.bg_btn.setCheckable(True)
        self.bg_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.bg_btn.setToolTip("Background mode: I work without your mouse and keyboard - they stay yours")
        self.bg_btn.clicked.connect(lambda _c=False: self.background_toggled.emit())
        self.work_btn = QPushButton("Work")
        self.work_btn.setObjectName("chipBtn")
        self.work_btn.setCheckable(True)
        self.work_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.work_btn.setToolTip("Work mode: give me a folder to work in - inside it I work freely, anything outside "
                                 "it I ask first")
        self.work_btn.clicked.connect(lambda _c=False: self.work_toggled.emit())
        self.usage_btn = QPushButton()          # how full the context is, what the AI models used (click: the list)
        self.usage_btn.setObjectName("toolBtn")
        self.usage_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.usage_btn.setToolTip("Usage and context")
        self.usage_btn.clicked.connect(self.usage_requested.emit)
        self._usage_hot = False
        self.model_btn = QPushButton("35B")     # which AI model this chat uses (click: change it)
        self.model_btn.setObjectName("modelBtn")
        self.model_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.model_btn.clicked.connect(self.model_menu_requested.emit)
        self._model_temp = False
        self.send_btn = QPushButton()
        self.send_btn.setObjectName("sendBtn")
        self.send_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.send_btn.clicked.connect(self._send_click)
        tools = QHBoxLayout()
        tools.setContentsMargins(0, 0, 0, 0)
        tools.addWidget(self.attach_btn)
        tools.addWidget(self.auto_btn)
        tools.addWidget(self.bg_btn)
        tools.addWidget(self.work_btn)
        tools.addStretch(1)
        tools.addWidget(self.usage_btn)
        tools.addWidget(self.model_btn)
        tools.addWidget(self.send_btn)
        self._comp_lay = QVBoxLayout(self.composer)
        self._comp_lay.addWidget(self.files_row)
        self._comp_lay.addWidget(self.input)
        self._comp_lay.addLayout(tools)
        # the saved chats: a search field and the list, in place of the messages
        self._hist_on = False
        self._hist_items: list = []                 # chats.ChatInfo, model = its label
        self._hist_current: str | None = None
        self._hist_confirm = ""                     # a chat id ("delete?" asked) or "*" (delete all?)
        self.hist_panel = QFrame()
        self.hist_search = QLineEdit()
        self.hist_search.setPlaceholderText("Search your chats…")
        self.hist_search.textChanged.connect(lambda _t: self._render_history())
        self.hist_view = QTextBrowser()
        self.hist_view.setOpenExternalLinks(False)
        self.hist_view.setOpenLinks(False)
        self.hist_view.anchorClicked.connect(self._history_link)
        self.hist_view.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        hl = QVBoxLayout(self.hist_panel)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.addWidget(self.hist_search)
        hl.addWidget(self.hist_view, 1)
        self.hist_panel.hide()
        # everything below the title bar: one column (in fullscreen narrower, in the middle)
        self.column = QWidget()
        self._col = QVBoxLayout(self.column)
        self._col.setContentsMargins(0, 0, 0, 0)
        self._col.addWidget(self.view, 1)
        self._col.addWidget(self.hist_panel, 1)
        self._col.addWidget(self.vm_view)
        self._col.addWidget(self.vm_bar)
        self._col.addWidget(self.model_bar)
        self._col.addWidget(self.watch_bar)
        self._col.addWidget(self.confirm)
        self._col.addWidget(self.choice)
        self._col.addWidget(self.work_bar)
        self._col.addWidget(self.composer)
        # the side panels, in the free space of a wide chat: the workspace's files left; music and usage right
        self.panels_enabled = True
        self._panels_on = False
        self.music = MusicPanel(sprites)
        self.usage_panel = UsagePanel()
        self.usage_panel.clicked.connect(self.usage_item.emit)
        self.files_panel = FilesPanel(sprites)
        self.files_panel.path_action.connect(self._tree_action)
        self.files_panel.choose_folder.connect(self.work_toggled.emit)      # (work mode off: it picks a folder)
        self.todo_panel = TodoPanel(sprites)        # (the user's own to-do lists - the app binds its store)
        self.todo_panel.open_chat.connect(self.history_open.emit)
        self.todo_panel.collapsed_changed.connect(lambda _c: self._left_stretch())
        self.left_panel = QWidget()
        self._left = QVBoxLayout(self.left_panel)
        self._left.setContentsMargins(0, 0, 0, 0)
        self._left.addWidget(self.todo_panel, 1)
        self._left.addWidget(self.files_panel, 0)
        self._left.addStretch(0)
        self.right_panel = QWidget()
        self._right = QVBoxLayout(self.right_panel)
        self._right.setContentsMargins(0, 0, 0, 0)
        self._right.addWidget(self.music)
        self._right.addWidget(self.usage_panel)
        self._right.addStretch(1)
        self.left_panel.hide()
        self.right_panel.hide()
        self.lay = QHBoxLayout(self)
        self.lay.addWidget(self.left_panel)
        self.lay.addStretch(0)
        self.lay.addWidget(self.column, 1)
        self.lay.addStretch(0)
        self.lay.addWidget(self.right_panel)
        self._grips = {side: _Grip(self, side) for side in "tblr"}     # (on top of everything else)
        self._set_window_icon()
        self.apply_scale(2)
        QShortcut(QKeySequence("Ctrl+N"), self, activated=lambda: (self.hide_history(), self.new_chat_requested.emit()))
        QShortcut(QKeySequence("Ctrl+H"), self, activated=self.history_toggled.emit)
        QShortcut(QKeySequence("F11"), self, activated=self.toggle_fullscreen)
        self.setToolTip("")
        self._flush()

    # ------------------------------------------------------------- scale/placement
    def apply_scale(self, u: int, dpi: int | None = None) -> None:
        """Size everything for one monitor: chrome in art pixels ``u``, fonts in device pixels."""
        self.u = max(1, u)
        u = self.u
        self.dpi = dpi or int(round(48 * u / theme.size_factor()))
        self.font_px = theme.font_px_for_dpi(self.dpi, 10)
        self.small_px = theme.font_px_for_dpi(self.dpi, 8.5)
        self.setStyleSheet(theme.chat_stylesheet(max(1, u // 2 + (u % 2)), self.font_px))
        st = theme.current()
        self.confirm_label.setStyleSheet(f"color:{st.text}; font-family:'Segoe UI'; font-size:{self.font_px}px;")
        self.choice_label.setStyleSheet(f"color:{st.text}; font-family:'Segoe UI'; font-size:{self.font_px}px;")
        self.watch_bar.setStyleSheet(f"color:{st.text}; background:{st.event_bubble}; font-family:'Segoe UI'; "
                                     f"font-size:{self.small_px}px; padding:{2 * u}px;")
        self.model_bar.setStyleSheet(f"color:{st.text}; background:{st.note_bubble}; font-family:'Segoe UI'; "
                                     f"font-size:{self.small_px}px; padding:{2 * u}px;")
        self.work_bar.setStyleSheet(f"color:{st.text}; background:{st.event_bubble}; font-family:'Segoe UI'; "
                                    f"font-size:{self.small_px}px; padding:{2 * u}px;")
        self.vm_bar.setStyleSheet(f"color:{st.text}; background:{st.event_bubble}; font-family:'Segoe UI'; "
                                  f"font-size:{self.small_px}px; padding:{2 * u}px;")
        self.vm_view.setStyleSheet(f"background:{st.code_bg}; border:{u}px solid {st.accent};")
        if getattr(self, "_vm_state", None):
            self.set_vm(*self._vm_state)
        if getattr(self, "workspace", None):
            self.set_workspace(self.workspace)
        self._style_model_btn()
        self._style_view()
        if getattr(self, "_watch_items", None):
            self.set_watches(self._watch_items)
        self.lay.setContentsMargins(5 * u, (7 + 8) * u, 6 * u, 6 * u)
        self._col.setSpacing(3 * u)
        self._left.setSpacing(3 * u)
        self._right.setSpacing(3 * u)
        self.music.apply_scale(u, self.font_px)
        self.usage_panel.apply_scale(u, self.font_px)
        self.files_panel.apply_scale(u, self.font_px)
        self.todo_panel.apply_scale(u, self.font_px)
        self._comp_lay.setContentsMargins(3 * u, 2 * u, 2 * u, 2 * u)
        self._comp_lay.setSpacing(u)
        self._files_lay.setSpacing(2 * u)
        self.hist_panel.layout().setSpacing(3 * u)
        ic = QSize(9 * u, 9 * u)
        for b in (self.attach_btn, self.send_btn, self.auto_btn, self.bg_btn, self.work_btn, self.usage_btn):
            b.setIconSize(ic)
        self.attach_btn.setIcon(QIcon(self.sprites.icon("plus", u)))
        self.usage_btn.setIcon(QIcon(self.sprites.icon("usage_hot" if self._usage_hot else "usage", u)))
        self._sync_chips()
        self.set_busy(self._busy)
        self.input.fit()
        self._update_column()
        if self._full:
            self.setGeometry(self._screen_area())
        else:
            self.resize(*self._want_size())
        self._place_grips()
        self._render_files()
        self._reset_view()     # lay the text out again with the new font metrics

    def _set_window_icon(self) -> None:
        icon = QIcon()
        for s in (16, 24, 32, 48, 64, 128, 256):
            icon.addPixmap(self.sprites.face_icon(s))
        self.setWindowIcon(icon)

    def _check_dpi(self) -> None:
        """Moved to a monitor with another DPI: rescale (Windows/Qt would only stretch the window)."""
        if not self.isVisible() or self.isMinimized():
            return
        dpi = win32.window_dpi(int(self.winId()))
        if dpi and dpi != self.dpi:
            old_u = self.u
            self.apply_scale(theme.unit_for_dpi(dpi), dpi)
            if self._drag is not None and old_u:
                self._drag = QPoint(int(self._drag.x() * self.u / old_u), int(self._drag.y() * self.u / old_u))
        elif self._full:
            area = self._screen_area()
            if self.geometry() != area:
                self.setGeometry(area)                          # (the taskbar or the resolution changed)
        elif (self.width(), self.height()) != self._want_size():
            self.resize(*self._want_size())                     # undo a stretch from the DPI change

    def showEvent(self, e) -> None:  # type: ignore[no-untyped-def]  # noqa: N802
        super().showEvent(e)
        self._sync_media()
        hwnd = int(self.winId())
        if hwnd != self._styled_hwnd:
            # A frameless window has no minimize box: without it, clicking its taskbar button
            # doesn't minimize it (and Windows has no animation for it).
            self._styled_hwnd = hwnd
            style = win32.get_style(hwnd)
            want = style | win32.WS_MINIMIZEBOX | win32.WS_SYSMENU
            if want != style:
                win32.set_style(hwnd, want)

    def moveEvent(self, e) -> None:  # type: ignore[no-untyped-def]
        super().moveEvent(e)
        self._dpi_check.start()

    def resizeEvent(self, e) -> None:  # type: ignore[no-untyped-def]
        super().resizeEvent(e)
        self._place_grips()
        self._update_column()
        self._dpi_check.start()
        if self._vm_pix is not None and self.vm_view.isVisible():
            self._show_vm_pix()

    def hideEvent(self, e) -> None:  # type: ignore[no-untyped-def]  # noqa: N802
        super().hideEvent(e)
        self._sync_media()

    def changeEvent(self, e) -> None:  # type: ignore[no-untyped-def]  # noqa: N802
        super().changeEvent(e)
        if e.type() == QEvent.Type.WindowStateChange:
            self._sync_media()

    def _sync_media(self) -> None:
        """The music panel asks Windows what plays only while it can be seen."""
        music = getattr(self, "music", None)
        if music is not None:
            music.set_watching(self._panels_on and self.isVisible() and not self.isMinimized())

    # ------------------------------------------------------------- size / fullscreen
    @property
    def is_full(self) -> bool:
        return self._full

    @property
    def size_u(self) -> tuple[float, float]:
        """The size the user gave it, in art pixels."""
        return self._size_u

    def set_layout(self, size_u: object, full: bool) -> None:
        """The saved size (art pixels) and fullscreen, before the chat is shown."""
        try:
            w, h = (float(v) for v in size_u)  # type: ignore[attr-defined]
        except (TypeError, ValueError):
            w, h = self.SIZE_U
        if not (w == w and h == h) or max(w, h) > 10_000:     # (NaN, nonsense)
            w, h = self.SIZE_U
        self._size_u = (max(self.MIN_U[0], w), max(self.MIN_U[1], h))
        self._full = bool(full)
        self._update_column()
        if not self._full:
            self.resize(*self._want_size())

    def _screen_area(self, at: QPoint | None = None) -> QRect:
        """The work area (without the taskbar) of the screen the chat is on."""
        sc = (QGuiApplication.screenAt(at if at is not None else self.geometry().center()) or self.screen()
              or QGuiApplication.primaryScreen())
        return sc.availableGeometry() if sc is not None else QRect(0, 0, 1920, 1080)

    def _want_size(self, area: QRect | None = None) -> tuple[int, int]:
        """The user's size in device pixels (never bigger than the screen)."""
        area = area or self._screen_area()
        return (min(int(round(self._size_u[0] * self.u)), area.width()),
                min(int(round(self._size_u[1] * self.u)), area.height()))

    def _update_column(self) -> None:
        """Fullscreen (or a very wide chat): the conversation and the composer stay a readable column in the
        middle - with the side panels in the free space left and right, when both fit."""
        fp, u = self.font_px, self.u
        col = self.COLUMN_EM * fp
        if getattr(self, "left_panel", None) is None:
            self.column.setMaximumWidth(col if self._full else 16_777_215)
            return
        room = self.panels_enabled and self.width() >= col + 2 * self.PANEL_MIN_EM * fp + 16 * u
        self.column.setMaximumWidth(col if (self._full or room) else 16_777_215)
        if room:
            side = (self.width() - col - 11 * u) // 2 - 4 * u
            pw = max(self.PANEL_MIN_EM * fp, min(self.PANEL_MAX_EM * fp, side))
            self.left_panel.setFixedWidth(pw)
            self.right_panel.setFixedWidth(pw)
        if room != self._panels_on:
            self._panels_on = room
            self.left_panel.setVisible(room)
            self.right_panel.setVisible(room)
            self._sync_media()
            self.panels_changed.emit(room)

    @property
    def panels_visible(self) -> bool:
        return self._panels_on

    def set_panels_enabled(self, on: bool) -> None:
        """Settings: the side panels (music, usage, files) - they still only show when the chat is wide."""
        self.panels_enabled = bool(on)
        self._update_column()

    def set_usage_items(self, items: list) -> None:
        """The usage panel: the usage button's list (menu.MenuItem rows)."""
        self.usage_panel.set_items(items)

    def toggle_fullscreen(self) -> None:
        self.set_fullscreen(not self._full)

    def set_fullscreen(self, on: bool) -> None:
        """Fill the screen's work area (the frame stays, the taskbar and the cat stay visible) - or
        go back to the size and place it had."""
        if on == self._full:
            return
        if on:
            self._normal_pos = self.pos()
            self._full = True
            self._drag = None
            self.setGeometry(self._screen_area())
        else:
            area = self._screen_area()
            self._full = False
            w, h = self._want_size(area)
            pos = self._normal_pos
            if pos is None or not area.contains(QRect(pos, QSize(w, h)).center()):
                pos = QPoint(area.center().x() - w // 2, area.center().y() - h // 2)
            x = max(area.left(), min(pos.x(), area.left() + area.width() - w))
            y = max(area.top(), min(pos.y(), area.top() + area.height() - h))
            self.setGeometry(x, y, w, h)
        self._update_column()
        self._place_grips()
        self.update()
        self.layout_changed.emit()

    def _place_grips(self) -> None:
        if not self._grips:
            return
        u = self.u
        m, top = max(4, 4 * u), max(3, 3 * u)       # (inside the layout's margins: no button is covered)
        w, h = self.width(), self.height()
        where = {"t": (0, 0, w, top), "b": (0, h - m, w, m), "l": (0, 0, m, h), "r": (w - m, 0, m, h)}
        for side, g in self._grips.items():
            g.setGeometry(*where[side])
            g.setVisible(not self._full)
            g.raise_()

    def _edges_at(self, pos: QPoint, side: str) -> str:
        """Which edges a grip moves from ``pos`` (window coordinates): near a corner, two."""
        c = 12 * self.u
        if side in ("t", "b"):
            return side + ("l" if pos.x() < c else "r" if pos.x() >= self.width() - c else "")
        return ("t" if pos.y() < c else "b" if pos.y() >= self.height() - c else "") + side

    def _resize_by(self, edges: str, start: QPoint, geo: QRect, now: QPoint) -> None:
        """A grip is dragged from ``start`` (the window was ``geo``) to ``now``."""
        u = self.u
        area = self._screen_area(now)
        dx, dy = now.x() - start.x(), now.y() - start.y()
        min_w = max(int(self.MIN_U[0] * u), self.minimumWidth())
        min_h = max(int(self.MIN_U[1] * u), self.minimumHeight())
        left, top = geo.x(), geo.y()
        right, bottom = left + geo.width(), top + geo.height()
        if "l" in edges:
            left = max(min(left + dx, right - min_w), right - area.width())
        if "r" in edges:
            right = min(max(right + dx, left + min_w), left + area.width())
        if "t" in edges:                           # (the title bar never goes above the screen)
            top = max(min(top + dy, bottom - min_h), bottom - area.height(), min(area.top(), geo.y()))
        if "b" in edges:
            bottom = min(max(bottom + dy, top + min_h), top + area.height())
        self._size_u = ((right - left) / u, (bottom - top) / u)
        self.setGeometry(left, top, right - left, bottom - top)

    def show_near(self, avoid: Rect, work: Rect, u: int, activate: bool = True) -> None:
        """``activate=False``: appear without taking the keyboard from the app the user is typing in.
        Minimized: it comes back (where it was)."""
        if u != self.u:
            self.apply_scale(u)
        if self.isMinimized():
            if not activate:
                return                              # (it stays in the taskbar; the app tells the user)
            self.showNormal()
        elif not self.isVisible():
            area = QRect(phys_to_qt(work[0], work[1]), QSize(work[2] - work[0], work[3] - work[1]))
            if self._full:
                self.setGeometry(area)              # (on the cat's screen)
            else:
                w, h = self._want_size(area)
                self.resize(w, h)
                x, y = place_near(avoid, (w, h), work, gap=6 * u)
                self.move(phys_to_qt(x, y))
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, not activate)
        self.show()
        self._dpi_check.start()
        if activate:
            self.raise_()
            self.activateWindow()
            self.input.setFocus()

    # ------------------------------------------------------------- painting / chrome
    def _buttons(self) -> dict[str, QRect]:
        """The title bar's buttons: the hamburger and the chat history top left; new chat, minimize, fullscreen,
        close top right."""
        u, w = self.u, self.width()
        return {"menu": QRect(4 * u, 3 * u, 9 * u, 9 * u), "history": QRect(17 * u, 3 * u, 9 * u, 9 * u),
                "new": QRect(w - 54 * u, 3 * u, 9 * u, 9 * u),
                "min": QRect(w - 41 * u, 3 * u, 9 * u, 9 * u), "full": QRect(w - 28 * u, 3 * u, 9 * u, 9 * u),
                "close": QRect(w - 15 * u, 3 * u, 9 * u, 9 * u)}

    def _button_at(self, pos: QPoint) -> str:
        u = self.u
        return next((k for k, r in self._buttons().items() if r.adjusted(-u, -u, u, u).contains(pos)), "")

    def _menu_rect(self) -> QRect:
        return self._buttons()["menu"]

    def _new_rect(self) -> QRect:
        return self._buttons()["new"]

    def _min_rect(self) -> QRect:
        return self._buttons()["min"]

    def _full_rect(self) -> QRect:
        return self._buttons()["full"]

    def _close_rect(self) -> QRect:
        return self._buttons()["close"]

    def paintEvent(self, _e: QPaintEvent) -> None:
        p = QPainter(self)
        u = self.u
        theme.draw_pixel_panel(p, self.rect(), u)
        theme.draw_title_bar(p, self.width(), u, "")
        icons = {"menu": "menu", "history": "history", "new": "compose", "min": "minimize",
                 "full": "unfull" if self._full else "full", "close": "close"}
        for key, r in self._buttons().items():
            if key == "history" and self._hist_on:       # (the history shows: the button stays pressed)
                p.fillRect(r.adjusted(-u, -u, u, u), QColor(0, 0, 0, 90))
            elif key == self._hover:
                p.fillRect(r.adjusted(-u, -u, u, u), QColor(0, 0, 0, 50))
            p.drawPixmap(r.topLeft(), self.sprites.icon(icons[key], u))
        p.end()

    def event(self, e: QEvent) -> bool:
        if e.type() == QEvent.Type.ToolTip:
            key = self._button_at(e.pos())
            if key:
                tip = "unfull" if key == "full" and self._full else "unhistory" if key == "history" and \
                    self._hist_on else key
                QToolTip.showText(e.globalPos(), self._TIPS[tip], self)
            else:
                QToolTip.hideText()
            return True
        return super().event(e)

    def leaveEvent(self, e) -> None:  # type: ignore[no-untyped-def]
        super().leaveEvent(e)
        if self._hover:
            self._hover = ""
            self.update()

    def set_auto_mode(self, on: bool) -> None:
        self.auto_mode = on
        self._sync_chips()

    def set_background(self, on: bool) -> None:
        """The Background chip: the AI works in the background (without the user's mouse/keyboard)."""
        self.background = on
        self._sync_chips()

    def _left_stretch(self) -> None:
        """The left side: an open to-do list and a workspace tree share the height; folded up / a hint stay small."""
        todo = 0 if self.todo_panel.collapsed else 1
        files = 1 if self.files_panel.folder else 0
        self._left.setStretch(0, todo)
        self._left.setStretch(1, files)
        self._left.setStretch(2, 0 if todo or files else 1)

    def set_workspace(self, folder: str | None) -> None:
        """Work mode: the chat's workspace folder (None: chat mode) - the Work chip and the bar above
        the message box (Change / Back to chat)."""
        self.workspace = folder or None
        self._sync_chips()
        self.input.setPlaceholderText(self._placeholder())
        self.files_panel.set_folder(self.workspace)
        self._left_stretch()
        if not self.workspace:
            self.work_bar.hide()
            return
        name = os.path.basename(self.workspace.rstrip("\\/")) or self.workspace
        self.work_bar.setText(f"📁 <b>{html.escape(name)}</b> - I work freely in this folder and ask before anything "
                              'outside it. <a href="change">Change</a> · <a href="leave">Back to chat</a>')
        self.work_bar.setToolTip(self.workspace)
        self.work_bar.show()

    def set_vm(self, status: str, live: bool, running: bool) -> None:
        """The VM bar: ``status`` ("" hides it) - with Watch live / Hide picture, Open window, Summary,
        Stop.  ``live``: the live picture shows (frames come through set_vm_frame)."""
        self._vm_state = (status, live, running) if status else None
        if not status:
            self.vm_bar.hide()
            self.vm_view.hide()
            self._vm_pix = None
            return
        links = []
        if running:
            links.append('<a href="nolive">Hide picture</a>' if live else '<a href="live">Watch live</a>')
            links.append('<a href="window">Open window</a>')
        links.append('<a href="summary">Summary</a>')
        if running:
            links.append('<a href="stop">Stop VM</a>')
        self.vm_bar.setText(f"🖥 {html.escape(status)} " + " · ".join(links))
        self.vm_bar.show()
        if not (live and running):
            self.vm_view.hide()
        elif self._vm_pix is not None:
            self._show_vm_pix()

    def set_vm_frame(self, data: bytes) -> None:
        """A new live picture of the VM (JPEG)."""
        pix = QPixmap()
        if not pix.loadFromData(data):
            return
        self._vm_pix = pix
        if self._vm_state is not None and self._vm_state[1] and self._vm_state[2]:
            self._show_vm_pix()

    def _show_vm_pix(self) -> None:
        if self._vm_pix is None:
            return
        w = max(40, self.column.width() - 2 * self.u)
        h = max(30, int(self.height() * (0.45 if self._full else 0.34)))
        self.vm_view.setPixmap(self._vm_pix.scaled(w, h, Qt.AspectRatioMode.KeepAspectRatio,
                                                   Qt.TransformationMode.SmoothTransformation))
        self.vm_view.show()

    def _work_link(self, link: str) -> None:
        if link == "change":
            self.workspace_change_requested.emit()
        elif link == "leave":
            self.work_toggled.emit()

    def pick_folder(self, start: str = "") -> str:
        """The folder picker for the workspace ("" if the user cancelled)."""
        return QFileDialog.getExistingDirectory(self, "Choose the folder I may work in", start or
                                                os.path.expanduser("~"))

    def _sync_chips(self) -> None:
        u = self.u
        for b, on, icons in ((self.auto_btn, self.auto_mode, ("bolt_on", "bolt_off")),
                             (self.bg_btn, self.background, ("ghost_on", "ghost_off")),
                             (self.work_btn, bool(getattr(self, "workspace", None)), ("folder_on", "folder_off"))):
            b.blockSignals(True)
            b.setChecked(on)
            b.blockSignals(False)
            b.setIcon(QIcon(self.sprites.icon(icons[0] if on else icons[1], u)))

    def _placeholder(self) -> str:
        if getattr(self, "workspace", None):
            return f"Give {naming.talk_to()} a task… (Shift+Enter: new line)"
        return f"Talk to {naming.talk_to()}… (Shift+Enter: new line)"

    def rename(self) -> None:
        """The cat got another name (Settings -> Name...): the message box, its messages."""
        self.input.setPlaceholderText(self._placeholder())
        self._shown = []                      # every message again (the name above the cat's ones)
        self._mark()
        self.update()

    def restyle(self) -> None:
        """The user picked another style or size: draw everything again."""
        self.apply_scale(theme.unit_for_dpi(self.dpi), self.dpi)
        if getattr(self, "_watch_items", None):
            self.set_watches(self._watch_items)
        self._set_window_icon()
        self.update()

    def set_usage(self, hot: bool, tip: str) -> None:
        """The usage button: orange bars when the context or a limit is almost full."""
        self._usage_hot = hot
        self.usage_btn.setIcon(QIcon(self.sprites.icon("usage_hot" if hot else "usage", self.u)))
        self.usage_btn.setToolTip(tip)

    def set_model_chip(self, text: str, temporary: bool, tip: str) -> None:
        """The model button: its short name; highlighted while this chat uses another model."""
        self.model_btn.setText(f"{text} ▾")
        self.model_btn.setToolTip(tip)
        self._model_temp = temporary
        self._style_model_btn()

    def _style_model_btn(self) -> None:
        st = theme.current()
        if getattr(self, "_model_temp", False):
            self.model_btn.setStyleSheet(f"background:{st.accent}; color:{st.on_accent};")
        else:
            self.model_btn.setStyleSheet("")

    def set_backdrop(self, choice: str, strength: str) -> None:
        """Settings -> Chat background: a picture behind the messages ('style': the style's own, 'none', one of
        the pictures, 'own:<file>': the user's own) - in the small and the big chat."""
        self.backdrop.set(choice, strength)
        self._style_view()
        self.view.viewport().update()

    def _style_view(self) -> None:
        """With a background the picture reaches the view's border (the text keeps its distance from it)."""
        su = max(1, self.u // 2 + self.u % 2)
        on = self.backdrop.active
        self.view.setStyleSheet("QTextBrowser { padding: 0px; }" if on else "")
        self.view.document().setDocumentMargin(4 + 2 * su if on else 4)

    def _composer_focus(self, on: bool) -> None:
        self.composer.setProperty("focus", on)
        self.composer.style().unpolish(self.composer)
        self.composer.style().polish(self.composer)

    def set_model_banner(self, text: str | None, link: tuple[str, str] | None = None) -> None:
        """Show what the AI is doing while it isn't ready (or which plan pays for it, with a
        link: (label, url)); None hides the bar."""
        if text:
            body = html.escape(text)
            if link:
                body += f' · <a href="{html.escape(link[1])}">{html.escape(link[0])}</a>'
            self.model_bar.setText(body)
            self.model_bar.show()
        else:
            self.model_bar.hide()

    def set_watches(self, items: list[tuple[int, str]]) -> None:
        """Show what the cat waits for (id, description); empty hides the bar."""
        self._watch_items = list(items)
        if not items:
            self.watch_bar.hide()
            return
        link = theme.current().link
        rows = [f'👀 {html.escape(text)} &nbsp;<a href="stop:{wid}" style="color:{link}">stop</a>'
                for wid, text in items[:5]]
        if len(items) > 5:
            rows.append(f"…and {len(items) - 5} more (/watches)")
        self.watch_bar.setText("<b>Watching for</b><br>" + "<br>".join(rows))
        self.watch_bar.show()

    def _watch_link(self, link: str) -> None:
        if link.startswith("stop:"):
            try:
                self.watch_cancel_requested.emit(int(link[5:]))
            except ValueError:
                pass

    def mousePressEvent(self, e: QMouseEvent) -> None:
        pos = e.position().toPoint()
        key = self._button_at(pos)
        if key and e.button() == Qt.MouseButton.LeftButton:
            if key == "close":
                self.hide()
            elif key == "full":
                self.toggle_fullscreen()
            elif key == "min":
                self.showMinimized()
            elif key == "new":
                self.hide_history()
                self.new_chat_requested.emit()
            elif key == "menu":
                self.menu_requested.emit()
            elif key == "history":
                self.history_toggled.emit()
            return
        if pos.y() <= 14 * self.u and not self._full:
            self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseDoubleClickEvent(self, e: QMouseEvent) -> None:
        """A double click on the title bar: fullscreen and back (like a window's maximize)."""
        pos = e.position().toPoint()
        if pos.y() <= 14 * self.u and not self._button_at(pos):
            self._drag = None
            self.toggle_fullscreen()

    def mouseMoveEvent(self, e: QMouseEvent) -> None:
        if self._drag is not None:
            self.move(e.globalPosition().toPoint() - self._drag)
            return
        key = self._button_at(e.position().toPoint())
        if key != self._hover:
            self._hover = key
            self.update()

    def mouseReleaseEvent(self, _e: QMouseEvent) -> None:
        self._drag = None

    def keyPressEvent(self, e: QKeyEvent) -> None:
        if e.key() == Qt.Key.Key_Escape:
            if self._hist_on:
                self.hide_history()
            elif self._busy:
                self.stop_requested.emit()
        else:
            super().keyPressEvent(e)

    def closeEvent(self, e: QCloseEvent) -> None:
        e.ignore()
        self.hide()

    # ------------------------------------------------------------- attachments
    def dragEnterEvent(self, e: QDragEnterEvent) -> None:  # noqa: N802
        if e.mimeData().hasUrls() and any(u.isLocalFile() for u in e.mimeData().urls()):
            e.acceptProposedAction()

    def dropEvent(self, e: QDropEvent) -> None:  # noqa: N802
        self.add_files([u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()])
        e.acceptProposedAction()

    def _pick_files(self) -> None:
        paths, _f = QFileDialog.getOpenFileNames(self, "Add files", self._pick_dir, _PICK_FILTER)
        if paths:
            self._pick_dir = str(Path(paths[0]).parent)
            self.add_files(paths)

    def add_files(self, paths: list[str]) -> None:
        """Attach files to the message being written (what can't be read says why, in the chat)."""
        for path in paths:
            if len(self._files) >= MAX_FILES:
                self.add("error", f"😿 At most {MAX_FILES} files per message.")
                break
            try:
                self._files.append(read_file(path))
            except AttachError as exc:
                self.add("error", f"😿 {exc}")
            except OSError as exc:
                self.add("error", f"😿 I couldn't read {Path(path).name}: {exc.strerror or exc}")
        self._render_files()
        self.input.setFocus()

    def _paste_image(self, img: QImage) -> None:
        if len(self._files) >= MAX_FILES:
            self.add("error", f"😿 At most {MAX_FILES} files per message.")
            return
        try:
            n = sum(1 for a in self._files if a.name.startswith("pasted picture"))
            self._files.append(from_image(img, f"pasted picture {n + 1}.png" if n else "pasted picture.png"))
        except AttachError as exc:
            self.add("error", f"😿 {exc}")
        self._render_files()

    def _remove_file(self, i: int) -> None:
        if 0 <= i < len(self._files):
            del self._files[i]
            self._render_files()

    def _render_files(self) -> None:
        while self._files_lay.count():
            item = self._files_lay.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        for i, a in enumerate(self._files):
            name = a.name if len(a.name) <= 28 else a.name[:25] + "…"
            b = QPushButton(f"{a.label[:2]}{name}  ✕")
            b.setObjectName("fileChip")
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setToolTip(f"{a.name}" + (f" ({a.note})" if a.note else "") + " - click to remove it")
            b.clicked.connect(lambda _c=False, k=i: self._remove_file(k))
            self._files_lay.addWidget(b)
        self._files_lay.addStretch(1)
        self.files_row.setVisible(bool(self._files))

    @property
    def attachments(self) -> list[Attachment]:
        return list(self._files)

    def take_outgoing(self) -> list[Attachment]:
        """The files sent with the message just sent (once)."""
        out, self._outgoing = self._outgoing, []
        return out

    # ------------------------------------------------------------- saved chats
    @property
    def history_shown(self) -> bool:
        return self._hist_on

    def show_history(self, items: list, current: str | None) -> None:
        """The saved chats (newest first) in place of the messages; ``current`` = the open one."""
        self._hist_items, self._hist_current, self._hist_confirm = list(items), current, ""
        if not self._hist_on:
            self._hist_on = True
            self.hist_search.blockSignals(True)
            self.hist_search.clear()
            self.hist_search.blockSignals(False)
            self.view.hide()
            self.hist_panel.show()
            self.update()
        self._render_history()
        if self.isVisible():
            self.hist_search.setFocus()

    def set_history(self, items: list, current: str | None) -> None:
        """The list changed (a chat deleted): shown again, the search stays."""
        self._hist_items, self._hist_current, self._hist_confirm = list(items), current, ""
        self._render_history()

    def hide_history(self) -> None:
        if not self._hist_on:
            return
        self._hist_on = False
        self.hist_panel.hide()
        self.view.show()
        self.update()
        if self.isVisible():
            self.input.setFocus()

    @staticmethod
    def _when(t: float) -> str:
        from datetime import datetime, timedelta

        d = datetime.fromtimestamp(t)
        today = datetime.now().date()
        if d.date() == today:
            return f"Today {d:%H:%M}"
        if d.date() == today - timedelta(days=1):
            return f"Yesterday {d:%H:%M}"
        return f"{d:%d %b %H:%M}" if d.year == today.year else f"{d:%d %b %Y}"

    def _render_history(self) -> None:
        st = theme.current()
        px = self.small_px
        q = " ".join(self.hist_search.text().lower().split())
        items = [i for i in self._hist_items if not q or q in i.title.lower() or q in i.find]
        n = len(self._hist_items)
        a = f"text-decoration:none;color:{st.link}"
        if self._hist_confirm == "*":
            top = (f'Delete all {n} saved chat{"s" if n != 1 else ""}? This can\'t be undone. '
                   f'<a href="delall:yes" style="{a}"><b>yes, delete them</b></a> &nbsp; '
                   f'<a href="delall:no" style="{a}">no</a>')
        else:
            top = f'<a href="back:" style="{a}">← back to the chat</a> &nbsp;·&nbsp; <b>Your chats</b>'
            if n:
                top += (f' &nbsp;·&nbsp; {n} saved &nbsp;·&nbsp; '
                        f'<a href="delall:ask" style="text-decoration:none;color:{st.muted}">delete all</a>')
        parts = [f'<p style="color:{st.text};font-size:{px}px">{top}</p>']
        if not self._hist_items:
            parts.append(f'<p style="color:{st.muted}">No saved chats yet - every chat lands here once you\'ve '
                         'talked to me.</p>')
        elif not items:
            parts.append(f'<p style="color:{st.muted}">No chat matches “{html.escape(q)}”.</p>')
        for it in items:
            cur = it.id == self._hist_current
            bg = st.user_bubble if cur else st.cat_bubble
            meta = [self._when(it.updated), f"{it.count} message{'s' if it.count != 1 else ''}"]
            if it.model:
                meta.append(html.escape(it.model))
            if cur:
                meta.append("open now")
            if self._hist_confirm == it.id:
                act = (f'<a href="del:{it.id}:yes" style="text-decoration:none;color:{st.accent}"><b>delete?</b></a>'
                       f' &nbsp;<a href="del:{it.id}:no" style="{a}">no</a>')
            else:
                act = f'<a href="del:{it.id}" style="text-decoration:none;color:{st.muted}">delete</a>'
            parts.append(
                f'<table width="100%" cellspacing="0" cellpadding="6"><tr><td bgcolor="{bg}">'
                f'<a href="open:{it.id}" style="text-decoration:none;color:{st.text}"><b>{html.escape(it.title)}</b></a>'
                f'<br><span style="color:{st.muted};font-size:{px}px">{" · ".join(meta)}</span></td>'
                f'<td bgcolor="{bg}" align="right" valign="middle" style="white-space:nowrap">'
                f'<span style="font-size:{px}px;white-space:nowrap">{act}</span></td></tr></table>'
                '<p style="margin:0;font-size:4px">&nbsp;</p>')
        sb = self.hist_view.verticalScrollBar()
        keep = sb.value()
        self.hist_view.setHtml("".join(parts))
        sb.setValue(min(keep, sb.maximum()))

    def _history_link(self, url: QUrl) -> None:
        kind, _sep, rest = url.toString().partition(":")
        if kind == "back":
            self.hide_history()
        elif kind == "open":
            self.history_open.emit(rest)
        elif kind == "del":
            cid, _s, ans = rest.partition(":")
            self._hist_confirm = "" if ans else cid
            if ans == "yes":
                self.history_delete.emit(cid)
            else:
                self._render_history()
        elif kind == "delall":
            self._hist_confirm = "*" if rest == "ask" else ""
            if rest == "yes":
                self.history_delete_all.emit()
            else:
                self._render_history()

    def load(self, msgs: list[tuple[str, str]]) -> None:
        """Show a saved chat (role, text) in place of this one."""
        self._confirm_cb = None
        self.confirm_info = None
        self.confirm.hide()
        self.drop_choice()
        self.msgs = [Msg(r, t) for r, t in msgs] or [Msg("cat", GREETING)]
        self.set_busy(False)
        self.hide_history()
        self._reset_view()

    # ------------------------------------------------------------- messages
    def _send_click(self) -> None:
        if self._busy:              # the button is STOP while the cat is working
            self.stop_requested.emit()
        else:
            self._send()

    def _enter(self) -> None:
        """Enter in the message box: send - not while the cat works (the next message can be
        written meanwhile; STOP stops the cat)."""
        if not self._busy:
            self._send()

    def _send(self) -> None:
        if self._busy:
            return
        text = self.input.text().strip()
        if (not text and not self._files) or self._confirm_cb is not None:
            return
        self.hide_history()
        files, self._files = self._files, []
        self._render_files()
        self.input.clear()
        self._outgoing = files
        shown = "\n".join(([text] if text else []) + [a.label for a in files])
        self.add("user", shown)
        self.send_requested.emit(text)

    def send_external(self, text: str, files: list[Attachment]) -> bool:
        """A message written elsewhere (the phone), sent like one typed here - the message box here keeps its
        own draft.  Not while the cat works or a card waits (False)."""
        text = text.strip()
        if self._busy or self._confirm_cb is not None or (not text and not files):
            return False
        self.hide_history()
        self._outgoing = list(files)[:MAX_FILES]
        shown = "\n".join(([text] if text else []) + [a.label for a in self._outgoing])
        self.add("user", shown)
        self.send_requested.emit(text)
        return True

    def add(self, role: str, text: str) -> None:
        self.msgs.append(Msg(role, text))
        self._mark()

    def begin_cat(self) -> None:
        self.msgs.append(Msg("cat", ""))
        self.set_busy(True)
        self._mark()

    def append_cat(self, token: str) -> None:
        if not self.msgs or self.msgs[-1].role != "cat":
            self.msgs.append(Msg("cat", ""))
        self.msgs[-1].text += token
        self._mark()

    def reset(self) -> None:
        """Start over: fresh history, no pending confirmation, input enabled."""
        self._confirm_cb = None
        self.confirm_info = None
        self.confirm.hide()
        self.msgs = [Msg("cat", GREETING)]
        self.set_busy(False)
        self._reset_view()

    def set_cat_text(self, text: str) -> None:
        """Replace the text of the message currently being streamed."""
        if not self.msgs or self.msgs[-1].role != "cat":
            self.msgs.append(Msg("cat", ""))
        self.msgs[-1].text = text
        self._mark()

    def drop_last_cat(self) -> None:
        """Take back the cat's last message (it is about to answer again)."""
        if self.msgs and self.msgs[-1].role == "cat":
            self.msgs.pop()
            self._mark()

    def end_cat(self) -> None:
        if self.msgs and self.msgs[-1].role == "cat" and not self.msgs[-1].text.strip():
            self.msgs.pop()
        self.set_busy(False)
        self._mark()

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.send_btn.setIcon(QIcon(self.sprites.icon("stop" if busy else "send", self.u)))
        self.send_btn.setToolTip("Stop (or press Esc anywhere)" if busy else "Send (Enter)")
        self.send_btn.setProperty("busy", busy)
        self.send_btn.style().unpolish(self.send_btn)
        self.send_btn.style().polish(self.send_btn)
        if not busy and self.isVisible() and not self._hist_on:
            self.input.setFocus()

    def _open_link(self, url: QUrl) -> None:
        """A link in a message: a suggestion goes into the message box; a web page (e.g. a source the
        model used) opens in the browser - only web pages."""
        from PySide6.QtGui import QDesktopServices

        if url.scheme() == "suggest":
            self.input.setText(unquote(url.path()))
            self.input.setFocus()
        elif url.scheme() == "pcfile":
            action, _s, key = url.path().partition("/")
            self._file_link(action, key)
        elif url.scheme() in ("http", "https"):
            QDesktopServices.openUrl(url)

    def ask_confirm(self, text: str, cb: Callable[[str], None], allow_always: bool = False,
                    always_tip: str = "", yes_label: str = "YES") -> None:
        """Show a Yes/No card (plus ALWAYS for low-risk actions). ``cb`` gets
        "yes", "always" or "no".  ``always_tip``: what ALWAYS means here (admin rights: this chat only);
        ``yes_label``: the yes button (admin rights: NOW - just this once)."""
        self._confirm_cb = cb
        self._card_seq += 1
        self.confirm_info = {"id": self._card_seq, "text": text, "always": bool(allow_always), "yes": yes_label}
        self.confirm_label.setText(f"🐾 <b>May I?</b> {html.escape(text)}")
        self.confirm_label.setTextFormat(Qt.TextFormat.RichText)
        self.yes_btn.setText(yes_label)
        self.always_btn.setVisible(allow_always)
        self.always_btn.setToolTip(always_tip or "Yes, and don't ask again for this kind of action")
        self.confirm.show()
        self.yes_btn.setFocus()

    def ask_choice(self, text: str, options: list[tuple[str, str]], cb: Callable[[str], None]) -> None:
        """A card with its own answers: ``options`` are (key, BUTTON TEXT); ``cb`` gets the key.
        ``text`` is already HTML."""
        self._choice_cb = cb
        self._card_seq += 1
        self.choice_info = {"id": self._card_seq, "html": text, "options": [[k, lab] for k, lab in options]}
        self.choice_label.setText(text)
        for b in self._choice_btns:
            self._choice_row.removeWidget(b)
            b.deleteLater()
        self._choice_btns = []
        for i, (key, label) in enumerate(options):
            b = QPushButton(label)
            if i == len(options) - 1 and len(options) > 1:
                b.setObjectName("noBtn")
            b.clicked.connect(lambda _c=False, k=key: self._chose(k))
            self._choice_row.addWidget(b)
            self._choice_btns.append(b)
        self.choice.show()
        if self._choice_btns:
            self._choice_btns[0].setFocus()

    def _chose(self, key: str) -> None:
        cb, self._choice_cb = self._choice_cb, None
        self.choice_info = None
        self.choice.hide()
        if cb is not None:
            cb(key)

    def drop_choice(self) -> None:
        self._choice_cb = None
        self.choice_info = None
        self.choice.hide()

    def _answer(self, answer: str) -> None:
        cb, self._confirm_cb = self._confirm_cb, None
        self.confirm_info = None
        self.confirm.hide()
        if cb is not None:
            cb(answer)

    def answer_card(self, card: int, answer: str) -> bool:
        """An answer from elsewhere (the phone) to the card numbered ``card`` - only if that card still waits
        (an old answer never answers a newer card)."""
        if self.confirm_info is not None and self.confirm_info["id"] == card and self._confirm_cb is not None:
            if answer in ("yes", "no") or (answer == "always" and self.confirm_info["always"]):
                self._answer(answer)
                return True
            return False
        if self.choice_info is not None and self.choice_info["id"] == card and self._choice_cb is not None:
            if any(k == answer for k, _lab in self.choice_info["options"]):
                self._chose(answer)
                return True
        return False

    def _mark(self) -> None:
        self._dirty = True
        if not self._render_timer.isActive():
            self._render_timer.start()

    def _reset_view(self) -> None:
        self.view.clear()
        self._shown, self._starts = [], []
        self._mark()

    def _row_html(self, role: str, text: str) -> str:
        st = theme.current()
        px = self.small_px
        pad = 3 * self.u + 2
        if role == "user":                   # (right, like in the AI apps)
            return (f'<table width="100%" cellspacing="0" cellpadding="{pad}"><tr><td width="22%"></td>'
                    f'<td bgcolor="{st.user_bubble}">{md_to_html(text, px)}</td></tr></table>')
        if role == "cat":                    # (the name in the same table: a paragraph would join the line above)
            body = md_to_html(text, px) if text else "<i>mrrr… thinking 💭</i>"
            return (f'<table width="100%" cellspacing="0" cellpadding="{pad}">'
                    f'<tr><td colspan="2" style="padding:0px 0px 2px 0px;color:{st.muted};font-size:{px}px">'
                    f'<b>🐱 {html.escape(naming.label())}</b></td></tr>'
                    f'<tr><td bgcolor="{st.cat_bubble}">{body}</td><td width="8%"></td></tr></table>')
        if role == "suggest":                # a new chat: ideas to start with
            links = " ".join(f'<a href="suggest:{quote(s)}" style="text-decoration:none;color:{st.text}">'
                             f'<span style="background:{st.note_bubble}">&nbsp;{html.escape(s)}&nbsp;</span></a>'
                             f'&nbsp;' for s in SUGGESTIONS)
            return (f'<table width="100%" cellspacing="0" cellpadding="0"><tr><td style="font-size:{px}px">'
                    f'<p style="color:{st.muted};margin:0 0 3px 0">Try for example:</p>'
                    f'<p style="line-height:170%;margin:0">{links}</p></td></tr></table>')
        if role == "error":
            return (f'<table width="100%" cellspacing="0" cellpadding="{pad}"><tr>'
                    f'<td bgcolor="{st.error_bubble}">{md_to_html(text, px)}</td></tr></table>')
        if role == "event":
            return (f'<table width="100%" cellspacing="0" cellpadding="{pad}"><tr>'
                    f'<td bgcolor="{st.event_bubble}">{md_to_html(text, px)}</td></tr></table>')
        if role == "files":
            return self._files_html(text, pad, px)
        return (f'<table width="100%" cellspacing="0" cellpadding="0"><tr>'
                f'<td style="color:{st.muted};font-size:{px}px">✔ {md_to_html(text, px)}</td></tr></table>')

    # ------------------------------------------------------------- finished work: file cards
    def add_results(self, paths: list[str], note: str = "") -> None:
        """Files the cat hands over (finished work): a card each - Open, Show in folder, Copy, Save as."""
        self.add("files", json.dumps({"files": [str(p) for p in paths], "note": note}, ensure_ascii=False))

    def _thumb(self, path: Path, key: str) -> tuple[str, int, int] | None:
        """A picture's preview for its card: (the document's resource name, width, height) - None if it isn't a
        picture that can be read.  Read once at the size shown (big pictures never load whole), cached."""
        if path.suffix.lower() not in _PICTURE_EXT:
            return None
        try:
            st = path.stat()
        except OSError:
            return None
        if not 0 < st.st_size <= 60 * 2 ** 20:
            return None
        u = self.u
        max_w = max(60 * u, min(self.view.viewport().width() - 14 * u, 150 * u))
        max_h = 90 * u
        ck = (str(path), st.st_mtime_ns, st.st_size, max_w, max_h)
        img = self._thumbs.get(ck)
        if img is None:
            from PySide6.QtGui import QImageReader

            reader = QImageReader(str(path))
            reader.setAutoTransform(True)
            size = reader.size()
            if not reader.canRead() or not size.isValid() or size.isEmpty():
                return None
            scale = min(1.0, max_w / size.width(), max_h / size.height())
            reader.setScaledSize(QSize(max(1, int(size.width() * scale)), max(1, int(size.height() * scale))))
            img = reader.read()
            if img.isNull():
                return None
            if len(self._thumbs) > 60:
                self._thumbs.clear()
            self._thumbs[ck] = img
        name = f"pcthumb:{key}-{st.st_mtime_ns}-{img.width()}"
        self.view.document().addResource(QTextDocument.ResourceType.ImageResource.value, QUrl(name), img)
        return name, img.width(), img.height()

    def _files_html(self, text: str, pad: int, px: int) -> str:
        st = theme.current()
        try:
            data = json.loads(text)
        except ValueError:
            data = {"files": [ln for ln in text.splitlines() if ln.strip()]}
        rows = []
        for p in data.get("files") or []:
            path = Path(str(p))
            key = self._file_keys.setdefault(str(path), str(len(self._file_keys)))
            self._file_links[key] = str(path)
            there = path.exists()
            if path.is_dir():
                icon, size = "📁", "folder"
            else:
                icon = "🖼" if path.suffix.lower() in _PICTURE_EXT else "📦" if path.suffix.lower() in RUN_EXT else "📄"
                size = _size_text(path.stat().st_size) if there else "gone"
            acts = []
            if there and path.is_file() and path.suffix.lower() not in RUN_EXT:
                acts.append(("open", "Open"))
            if there:
                acts += [("show", "Show in folder"), ("copy", "Copy"), ("save", "Save as…")]
            links = " · ".join(f'<a href="pcfile:{a}/{key}" style="color:{st.accent}">{lab}</a>' for a, lab in acts)
            thumb = self._thumb(path, key) if there and path.is_file() else None
            pic = (f'<a href="pcfile:open/{key}"><img src="{thumb[0]}" width="{thumb[1]}" height="{thumb[2]}"></a><br>'
                   if thumb else "")
            rows.append(f'<tr><td bgcolor="{st.note_bubble}">{pic}{icon} <b>{html.escape(path.name)}</b> '
                        f'<span style="color:{st.muted};font-size:{px}px">{html.escape(size)} · '
                        f'{html.escape(str(path.parent))}</span><br>{links}</td></tr>')
        note = (f'<tr><td style="color:{st.muted};font-size:{px}px">{html.escape(data["note"])}</td></tr>'
                if data.get("note") else "")
        return (f'<table width="100%" cellspacing="2" cellpadding="{pad}">{note}{"".join(rows)}</table>')

    def _file_link(self, action: str, key: str) -> None:
        p = self._file_links.get(key)
        if p:
            self._path_action(action, Path(p))

    def _tree_action(self, action: str, path: str) -> None:
        """The workspace's file tree: open / show / copy / attach / copy_path / folder."""
        if action == "attach":
            self.add_files([path])
        elif action == "copy_path":
            QGuiApplication.clipboard().setText(path)
        elif action == "folder":
            if os.path.isdir(path):
                os.startfile(path)  # type: ignore[attr-defined]
        else:
            self._path_action(action, Path(path))

    def _path_action(self, action: str, path: Path) -> None:
        """Open (never a program - that's shown in its folder), show in folder, copy or save a file."""
        import shutil
        import subprocess

        if not path.exists():
            self.add("error", f"{path.name} isn't there any more.")
            return
        if action == "open" and path.is_file() and path.suffix.lower() in RUN_EXT:
            action = "show"
        if action == "open" and path.is_file():
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif action == "show":
            subprocess.Popen(["explorer", f"/select,{path}"])
        elif action == "copy":
            from PySide6.QtCore import QMimeData

            data = QMimeData()
            data.setUrls([QUrl.fromLocalFile(str(path))])
            data.setText(str(path))
            QGuiApplication.clipboard().setMimeData(data)
            self.add("info", f"Copied {path.name} - paste it into a folder, Teams or an email (Ctrl+V).")
        elif action == "save":
            start = os.path.join(os.path.expanduser("~"), "Downloads", path.name)
            dest = (QFileDialog.getExistingDirectory(self, f"Copy the folder {path.name} into…", os.path.dirname(start))
                    if path.is_dir() else QFileDialog.getSaveFileName(self, f"Save {path.name} as", start)[0])
            if not dest:
                return
            try:
                if path.is_dir():
                    shutil.copytree(path, Path(dest) / path.name)
                else:
                    shutil.copy2(path, dest)
            except OSError as exc:
                self.add("error", f"Couldn't save it there: {exc}")
                return
            self.add("info", f"Saved {path.name} to {dest}.")

    def _flush(self) -> None:
        """Update the view in place: only messages that changed (usually the one being
        streamed) are redrawn, so the scroll position stays where the user put it."""
        if not self._dirty:
            self._render_timer.stop()
            return
        self._dirty = False
        rows = [(m.role, m.text) for m in self.msgs]
        if rows == [("cat", GREETING)]:
            rows.append(("suggest", ""))
        same = 0
        while same < min(len(rows), len(self._shown)) and rows[same] == self._shown[same]:
            same += 1
        if same == len(rows) == len(self._shown):
            return
        sb = self.view.verticalScrollBar()
        at_bottom = sb.value() >= sb.maximum() - 6
        keep = sb.value()
        doc = self.view.document()
        cur = QTextCursor(doc)
        cur.beginEditBlock()
        if same == 0:
            doc.clear()
            self._starts = []
        elif same < len(self._starts):   # a shown message changed: redraw it and everything after it
            cur.setPosition(self._starts[same])
            cur.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
            cur.removeSelectedText()
            del self._starts[same:]
        gap = 3 * self.u + 2
        for role, text in rows[same:]:
            cur.movePosition(QTextCursor.MoveOperation.End)
            self._starts.append(cur.position())
            cur.insertHtml(self._row_html(role, text))
            cur.insertHtml(f'<p style="margin:0;font-size:{gap}px">&nbsp;</p>')
        cur.endEditBlock()
        self._shown = rows
        # follow new text only if the user was already at the bottom; otherwise stay put
        sb.setValue(sb.maximum() if at_bottom else min(keep, sb.maximum()))
