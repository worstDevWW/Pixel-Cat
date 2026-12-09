"""Files the user attaches to a chat message (the chat's + button, drag and drop, pasting).

Pictures go to the AI as pictures (PNG, at most ``MAX_SIDE`` pixels on the longer side);
text files, code and Word documents as their text (at most ``MAX_CHARS`` characters each).
Everything is read when it's attached - the AI never gets a path to go and read itself.
"""
from __future__ import annotations

import base64
import html
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt
from PySide6.QtGui import QImage

MAX_FILES = 8                       # per message
MAX_BYTES = 25 * 1024 * 1024        # a file bigger than this isn't read at all
MAX_CHARS = 60_000                  # a text file's text, per file
MAX_SIDE = 1568                     # pictures: the longer side, in pixels
PICTURES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}


class AttachError(Exception):
    """This file can't be attached (the message says why, for the user)."""


@dataclass
class Attachment:
    name: str
    kind: str          # "image" (data: PNG, base64) | "text" (data: the text)
    data: str
    note: str = ""     # e.g. "shortened to the first 60,000 characters"

    @property
    def label(self) -> str:
        return ("🖼 " if self.kind == "image" else "📎 ") + self.name


def from_image(img: QImage, name: str = "picture.png") -> Attachment:
    """A picture (pasted, or read from a file), made small enough for the AI."""
    if img.isNull():
        raise AttachError(f"{name} isn't a picture I can read")
    if max(img.width(), img.height()) > MAX_SIDE:
        img = img.scaled(MAX_SIDE, MAX_SIDE, Qt.AspectRatioMode.KeepAspectRatio,
                         Qt.TransformationMode.SmoothTransformation)
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return Attachment(name, "image", base64.b64encode(bytes(ba.data())).decode("ascii"))


def _docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml").decode("utf-8", errors="replace")
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<w:tab/>", "\t", xml)
    xml = re.sub(r"<w:br/>", "\n", xml)
    return html.unescape(re.sub(r"<[^>]+>", "", xml))


def read_file(path: str | Path) -> Attachment:
    """A file from the PC as an attachment - or AttachError with the reason."""
    p = Path(path)
    if not p.is_file():
        raise AttachError(f"{p.name or path} isn't a file (folders can't be attached)")
    size = p.stat().st_size
    if size > MAX_BYTES:
        raise AttachError(f"{p.name} is too big ({size / 1024 / 1024:.0f} MB) - files up to "
                          f"{MAX_BYTES // 1024 // 1024} MB can be attached")
    ext = p.suffix.lower()
    if ext in PICTURES:
        return from_image(QImage(str(p)), p.name)
    if ext == ".pdf":
        raise AttachError(f"{p.name}: PDFs can't be read here yet - copy its text into the chat, or save it as a "
                          ".txt file")
    if ext == ".docx":
        try:
            text = _docx_text(p)
        except (OSError, KeyError, zipfile.BadZipFile):
            raise AttachError(f"{p.name} isn't a Word document I can read") from None
    else:
        raw = p.read_bytes()
        if b"\x00" in raw[:8192] and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            raise AttachError(f"{p.name} isn't a text file - I can read pictures, text files, code and Word "
                              "documents (.docx)")
        for enc in ("utf-8-sig", "utf-16") if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "cp1252"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            text = raw.decode("utf-8", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    note = ""
    if len(text) > MAX_CHARS:
        text, note = text[:MAX_CHARS], f"shortened to the first {MAX_CHARS:,} characters"
    if not text.strip():
        raise AttachError(f"{p.name} is empty")
    return Attachment(p.name, "text", text, note)


def to_message(text: str, files: list[Attachment]) -> tuple[str, list[str]]:
    """The user's text with the attachments: (the message's text, its pictures as base64 PNG)."""
    parts = [text] if text.strip() else []
    images: list[str] = []
    for a in files:
        if a.kind == "image":
            images.append(a.data)
            parts.append(f"[Attached picture: {a.name}]")
        else:
            parts.append(f"[Attached file: {a.name}{' - ' + a.note if a.note else ''}]\n<<<FILE {a.name}\n{a.data}\n"
                         f"END OF FILE {a.name}>>>")
    if not parts:
        parts.append("(see the attachment)")
    return "\n\n".join(parts), images
