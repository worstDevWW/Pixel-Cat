"""Saved chats (the chat's menu -> Chat history, Ctrl+H, /history).

Every conversation is kept in ``%APPDATA%\\PixelCat\\chats`` - the newest ``KEEP``, older ones
are deleted - encrypted for this Windows account (DPAPI, like the save), so another account or
PC can't read them.  A chat holds what the chat window showed and what the AI remembers (its
history - without screenshots, and without a model's own replay blocks, which only count
within a running task), plus the chat's own model and effort.  An index (encrypted too)
keeps titles, dates and some text to search, so the list opens without opening every chat.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import paths, savecrypt

log = logging.getLogger(__name__)

KEEP = 100                     # chats kept (the oldest go first)
MAX_TEXT = 30_000              # characters of one message that are kept
FIND_CHARS = 8_000             # characters of a chat that the search looks at
_ID = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{4}$")


@dataclass
class ChatInfo:
    id: str
    title: str
    created: float
    updated: float
    count: int                 # messages the user wrote
    model: str                 # the model it used last (a tag)
    find: str = ""             # lower-case text to search
    tv: int = 0                # how its title was made (older index entries are titled again)


TITLE_VERSION = 2              # 2: summed up (summarize) - 1/0: the first 60 characters


def new_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


def _is_request(m: dict[str, Any]) -> bool:
    return m.get("role") == "user" and not m.get("_tool") and (not m.get("_wake") or bool(m.get("_task")))


def title_of(history: list[dict[str, Any]]) -> str:
    """The first thing the user asked, summed up in a few words."""
    first = next((str(m.get("content") or "") for m in history if _is_request(m)), "")
    return summarize(first)


# greetings, request phrasing and filler at the start / end of a request - English and German
_HEAD = re.compile(
    r"^(?:(?:hey|hi|hello|hallo|hoi|servus|gr[üu]e?zi|moin|yo|ok(?:ay)?|so|well|alright|hmm+|please|pls|plz|bitte|"
    r"kitty|cat|catty|pixel(?: cat)?|mieze|katze|dear)\b[\s,!.:;-]*"
    r"|(?:can|could|would|will) (?:you|u)(?: please| pls| maybe)?\b\s*"
    r"|i(?:'d| would) like (?:you )?to\b\s*|i (?:want|need)(?: you)? to\b\s*|i want you\b\s*|help me(?: to)?\b\s*"
    r"|let'?s\b\s*|(?:kannst|k[öo]nntest|w[üu]rdest) du(?: mir)?(?: bitte| mal)?\b\s*|bitte\b\s*"
    r"|ich (?:m[öo]chte|will|h[äa]tte gern(?:e)?),? dass du\b\s*|mach(?:e)? (?:mal|bitte)\b\s*)+", re.I)
_TAIL = re.compile(r"(?:[\s,]*(?:please|pls|plz|for me|thanks?(?: you)?|thx|bitte|danke(?: dir)?|merci|"
                   r"if you can|if possible|wenn du kannst|f[üu]r mich))+[\s.!?]*$", re.I)
_SMALL_END = {"a", "an", "the", "and", "or", "to", "of", "with", "for", "in", "on", "at", "my", "your", "then", "so",
              "und", "oder", "mit", "für", "im", "auf", "der", "die", "das", "den", "dem", "ein", "eine", "zu", "dann"}
_QUESTION = re.compile(r"^(?:what|how|why|when|where|who|which|is|are|do|does|did|can|could|should|was|wie|wo|"
                       r"warum|wann|wer|welche[rsn]?|ist|sind|kann|soll)\b", re.I)
TITLE_MAX = 48


def summarize(text: str, limit: int = TITLE_MAX) -> str:
    """A short title for a request - no model needed: the first real sentence, without greetings,
    "can you please" and the like, attachments or long links, cut at a word."""
    text = re.split(r"\n\s*\n\[Attached ", str(text), maxsplit=1)[0]          # (attached files' contents)
    text = re.sub(r"https?://(?:www\.)?([^/\s]+)\S*", r"\1", text)             # (a link: just its site)
    text = re.sub(r"[`*_#>]+", " ", text)
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+|\n+", text) if p.strip()]
    best, question = "", False
    for part in parts:
        core = _TAIL.sub("", _HEAD.sub("", part.strip())).strip(" \t,;:-.!?")
        if len(core.split()) >= 2 or (core and len(parts) == 1):
            best, question = core, part.rstrip().endswith("?")
            break
        best = best or core
    best = " ".join(best.split())
    if not best:
        line = " ".join(str(text).split())
        line = (line[: limit - 1].rstrip() + "…") if len(line) > limit else line
        return (line[0].upper() + line[1:]) if line else "(no text)"
    if len(best) > limit:
        words = best[: limit].split()[:-1] if " " in best[: limit] else [best[: limit - 1]]
        while len(words) > 1 and words[-1].lower().strip(",") in _SMALL_END:
            words.pop()
        best = " ".join(words).rstrip(",;:-") + "…"
    elif question and _QUESTION.match(best):
        best += "?"
    return best[0].upper() + best[1:]


def clean_history(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What is kept of the AI's history: no screenshots, no replay blocks, no huge texts."""
    out = []
    for m in history:
        c = {k: v for k, v in m.items() if k not in ("images", "raw")}
        text = c.get("content")
        if isinstance(text, str):
            if m.get("images"):
                text += (" (the attached picture isn't kept)" if c.get("role") == "user" and not c.get("_tool")
                         else " (a screenshot was here - not kept)")
            if len(text) > MAX_TEXT:
                text = text[:MAX_TEXT] + " ...(shortened)"
            c["content"] = text
        out.append(c)
    return out


class ChatStore:
    def __init__(self, folder: Path | None = None) -> None:
        self._folder = folder

    # ------------------------------------------------------------------ files
    def folder(self) -> Path:
        d = self._folder or paths.data_dir() / "chats"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _file(self, cid: str) -> Path:
        if not _ID.match(cid):
            raise ValueError(f"not a chat id: {cid!r}")
        return self.folder() / f"{cid}.chat"

    @staticmethod
    def _read(path: Path) -> Any:
        return json.loads(savecrypt.unprotect(path.read_bytes()).decode("utf-8"))

    @staticmethod
    def _write(path: Path, data: Any) -> None:
        blob = savecrypt.protect(json.dumps(data, ensure_ascii=False, separators=(",", ":"),
                                            default=str).encode("utf-8"))
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(blob)
        for attempt in range(20):        # (a virus scanner may hold the file for a moment)
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.05)

    # ------------------------------------------------------------------ the list
    def index(self) -> list[ChatInfo]:
        """All saved chats, the most recent first (read fresh: another cat may have saved one)."""
        path = self.folder() / "index.dat"
        items: list[ChatInfo] | None = None
        if path.is_file():
            try:
                items = [ChatInfo(**d) for d in self._read(path)]
            except Exception as exc:  # noqa: BLE001 - damaged: built again from the chats
                log.warning("chat index unreadable (%s) - rebuilding it", exc)
        if items is None or any(i.tv < TITLE_VERSION for i in items):
            items = self._rebuild()
        have = {p.stem for p in self.folder().glob("*.chat")}
        items = [i for i in items if i.id in have]
        return sorted(items, key=lambda i: i.updated, reverse=True)

    def _rebuild(self) -> list[ChatInfo]:
        out = []
        for p in self.folder().glob("*.chat"):
            try:
                out.append(self._info(self._read(p)))
            except Exception as exc:  # noqa: BLE001 - not ours / damaged: left alone
                log.warning("chat %s unreadable: %s", p.name, exc)
        if out:
            try:
                self._write_index(out)
            except OSError as exc:       # (shown anyway; written next time)
                log.warning("couldn't write the chat index: %s", exc)
        return out

    def _write_index(self, items: list[ChatInfo]) -> None:
        self._write(self.folder() / "index.dat", [asdict(i) for i in items])

    @staticmethod
    def _info(chat: dict[str, Any]) -> ChatInfo:
        msgs = chat.get("msgs") or []
        find = " ".join(str(t) for r, t in msgs if r in ("user", "cat")).lower()[:FIND_CHARS]
        title = str(chat.get("title") or "") if chat.get("fixed_title") else title_of(chat.get("history") or [])
        return ChatInfo(str(chat["id"]), title or "(no text)", float(chat.get("created") or 0),
                        float(chat.get("updated") or 0), sum(1 for m in chat.get("history") or [] if _is_request(m)),
                        str(chat.get("model") or ""), find, TITLE_VERSION)

    # ------------------------------------------------------------------ one chat
    def save(self, chat: dict[str, Any]) -> None:
        """Keep a chat (``id``, ``created``, ``msgs`` [[role, text]...], ``history``, ``model``,
        ``chat_model``, ``chat_effort``); the oldest beyond ``KEEP`` are deleted."""
        chat = dict(chat, v=1, updated=time.time(), title=str(chat.get("title") or "")[:80] if chat.get("fixed_title")
                    else title_of(chat.get("history") or []))
        chat["history"] = clean_history(chat.get("history") or [])
        chat["msgs"] = [[r, t[:MAX_TEXT]] for r, t in chat.get("msgs") or [] if t]
        self._write(self._file(chat["id"]), chat)
        items = [i for i in self.index() if i.id != chat["id"]]
        items.insert(0, self._info(chat))
        for old in items[KEEP:]:
            self._remove(old.id)
        self._write_index(items[:KEEP])

    def load(self, cid: str) -> dict[str, Any] | None:
        try:
            chat = self._read(self._file(cid))
        except (OSError, ValueError, savecrypt.Unreadable) as exc:
            log.warning("chat %s can't be opened: %s", cid, exc)
            return None
        return chat if isinstance(chat, dict) and chat.get("id") == cid else None

    def _remove(self, cid: str) -> None:
        try:
            self._file(cid).unlink(missing_ok=True)
        except (OSError, ValueError) as exc:
            log.warning("couldn't delete chat %s: %s", cid, exc)

    def delete(self, cid: str) -> None:
        self._remove(cid)
        self._write_index([i for i in self.index() if i.id != cid])

    def delete_all(self) -> int:
        items = self.index()
        for i in items:
            self._remove(i.id)
        self._write_index([])
        return len(items)
