"""The user's own to-do list (the chat's left side panel): lists of tasks with notes, the same in every chat.

It's only for the user - the AI never sees it (it isn't in the prompt, the tools or the history).  It lives in
the protected save (``SavedState.todos``, a plain dict - this module keeps it tidy):

    {"lists": [{"id", "name", "items": [{"id", "text", "note", "done", "chat", "created", "done_at"}]}],
     "current": the list shown, "collapsed": bool, "show_done": bool}

``chat`` is the id of the chat the task was written in: in any other chat the panel says where it came from.
``TodoStore.changed`` fires after every change (every panel showing it updates; the app saves).
"""
from __future__ import annotations

import secrets
import time
from typing import Any

from PySide6.QtCore import QObject, Signal

MAX_LISTS = 30
MAX_ITEMS = 500                    # per list
MAX_TEXT, MAX_NOTE, MAX_NAME = 500, 10_000, 60
DEFAULT_LIST = "My tasks"


def _id() -> str:
    return secrets.token_hex(5)


def _item(d: Any) -> dict[str, Any] | None:
    if not isinstance(d, dict):
        return None
    text = str(d.get("text") or "").strip()[:MAX_TEXT]
    if not text:
        return None
    return {"id": str(d.get("id") or _id())[:20], "text": text, "note": str(d.get("note") or "")[:MAX_NOTE],
            "done": d.get("done") is True, "chat": str(d.get("chat") or "")[:40],
            "created": float(d.get("created") or 0) if isinstance(d.get("created"), (int, float)) else 0.0,
            "done_at": float(d.get("done_at") or 0) if isinstance(d.get("done_at"), (int, float)) else 0.0}


def clean(data: Any) -> dict[str, Any]:
    """The saved dict, checked: unknown or broken parts dropped, at least one list."""
    data = data if isinstance(data, dict) else {}
    lists = []
    seen: set[str] = set()
    for lst in data.get("lists") or []:
        if not isinstance(lst, dict) or len(lists) >= MAX_LISTS:
            continue
        lid = str(lst.get("id") or _id())[:20]
        if lid in seen:
            continue
        seen.add(lid)
        items = [i for i in (_item(d) for d in lst.get("items") or []) if i is not None][:MAX_ITEMS]
        lists.append({"id": lid, "name": str(lst.get("name") or DEFAULT_LIST).strip()[:MAX_NAME] or DEFAULT_LIST,
                      "items": items})
    if not lists:
        lists = [{"id": _id(), "name": DEFAULT_LIST, "items": []}]
    cur = data.get("current")
    return {"lists": lists, "current": cur if any(lst["id"] == cur for lst in lists) else lists[0]["id"],
            "collapsed": data.get("collapsed") is True, "show_done": data.get("show_done") is not False}


class TodoStore(QObject):
    """The to-do lists.  Works on ``data`` in place (the save's own dict), so saving the save saves them."""

    changed = Signal()

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.data: dict[str, Any] = data if data is not None else {}
        fixed = clean(self.data)
        self.data.clear()
        self.data.update(fixed)
        self._undo: tuple[str, int, dict[str, Any]] | None = None   # (list id, where, the item) - the last delete

    # -- reading ----------------------------------------------------------------------------------------
    @property
    def lists(self) -> list[dict[str, Any]]:
        return self.data["lists"]

    @property
    def current(self) -> dict[str, Any]:
        return self.list(self.data["current"]) or self.lists[0]

    def list(self, lid: str) -> dict[str, Any] | None:
        return next((lst for lst in self.lists if lst["id"] == lid), None)

    def find(self, iid: str) -> tuple[dict[str, Any], int, dict[str, Any]] | None:
        """(its list, where, the item)."""
        for lst in self.lists:
            for k, it in enumerate(lst["items"]):
                if it["id"] == iid:
                    return lst, k, it
        return None

    def open_items(self, lst: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        return [i for i in (lst or self.current)["items"] if not i["done"]]

    def done_items(self, lst: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Done tasks, the latest first."""
        return sorted((i for i in (lst or self.current)["items"] if i["done"]), key=lambda i: -i["done_at"])

    @property
    def can_undo(self) -> bool:
        return self._undo is not None

    # -- changing -----------------------------------------------------------------------------------------
    def _changed(self) -> None:
        self.changed.emit()

    def set_flag(self, name: str, on: bool) -> None:
        if name in ("collapsed", "show_done") and self.data.get(name) != bool(on):
            self.data[name] = bool(on)
            self._changed()

    def select(self, lid: str) -> None:
        if self.list(lid) is not None and self.data["current"] != lid:
            self.data["current"] = lid
            self._changed()

    def add_list(self, name: str) -> dict[str, Any] | None:
        if len(self.lists) >= MAX_LISTS:
            return None
        lst = {"id": _id(), "name": name.strip()[:MAX_NAME] or "New list", "items": []}
        self.lists.append(lst)
        self.data["current"] = lst["id"]
        self._changed()
        return lst

    def rename_list(self, lid: str, name: str) -> None:
        lst = self.list(lid)
        name = name.strip()[:MAX_NAME]
        if lst is not None and name and name != lst["name"]:
            lst["name"] = name
            self._changed()

    def delete_list(self, lid: str) -> None:
        """A list and its tasks go (the last one stays - it's emptied instead)."""
        lst = self.list(lid)
        if lst is None:
            return
        if len(self.lists) == 1:
            lst["items"].clear()
        else:
            self.lists.remove(lst)
            if self.data["current"] == lid:
                self.data["current"] = self.lists[0]["id"]
        self._undo = None
        self._changed()

    def add(self, text: str, chat: str = "", lid: str | None = None) -> dict[str, Any] | None:
        """A new task at the end of the open ones (``chat``: the chat it was written in)."""
        lst = self.list(lid) if lid else self.current
        text = " ".join(text.split())[:MAX_TEXT]
        if lst is None or not text or len(lst["items"]) >= MAX_ITEMS:
            return None
        it = {"id": _id(), "text": text, "note": "", "done": False, "chat": chat or "", "created": time.time(),
              "done_at": 0.0}
        opened = [k for k, i in enumerate(lst["items"]) if not i["done"]]
        lst["items"].insert(opened[-1] + 1 if opened else 0, it)
        self._changed()
        return it

    def update(self, iid: str, text: str | None = None, note: str | None = None) -> None:
        f = self.find(iid)
        if f is None:
            return
        it = f[2]
        new_text = " ".join(text.split())[:MAX_TEXT] if text is not None else it["text"]
        new_note = note[:MAX_NOTE] if note is not None else it["note"]
        if new_text and (new_text, new_note) != (it["text"], it["note"]):
            it["text"], it["note"] = new_text, new_note
            self._changed()

    def set_done(self, iid: str, done: bool) -> None:
        f = self.find(iid)
        if f is None or f[2]["done"] == bool(done):
            return
        lst, k, it = f
        it["done"], it["done_at"] = bool(done), time.time() if done else 0.0
        if not done:                                 # (back to work: at the end of the open ones)
            lst["items"].pop(k)
            opened = [j for j, i in enumerate(lst["items"]) if not i["done"]]
            lst["items"].insert(opened[-1] + 1 if opened else 0, it)
        self._changed()

    def delete(self, iid: str) -> None:
        f = self.find(iid)
        if f is None:
            return
        lst, k, it = f
        lst["items"].pop(k)
        self._undo = (lst["id"], k, it)
        self._changed()

    def undo(self) -> bool:
        """The last deleted task comes back where it was."""
        if self._undo is None:
            return False
        lid, k, it = self._undo
        self._undo = None
        lst = self.list(lid) or self.current
        lst["items"].insert(min(k, len(lst["items"])), it)
        self._changed()
        return True

    def clear_done(self, lid: str | None = None) -> int:
        lst = self.list(lid) if lid else self.current
        if lst is None:
            return 0
        n = sum(1 for i in lst["items"] if i["done"])
        if n:
            lst["items"][:] = [i for i in lst["items"] if not i["done"]]
            self._undo = None
            self._changed()
        return n

    def reorder(self, ids: list[str]) -> None:
        """The open tasks of the current list in this order (dragged around)."""
        lst = self.current
        opened = {i["id"]: i for i in lst["items"] if not i["done"]}
        if sorted(ids) != sorted(opened):
            return
        new = [opened[i] for i in ids] + [i for i in lst["items"] if i["done"]]
        if [i["id"] for i in new] != [i["id"] for i in lst["items"]]:
            lst["items"][:] = new
            self._changed()

    def move_to(self, iid: str, lid: str) -> None:
        f = self.find(iid)
        dest = self.list(lid)
        if f is None or dest is None or f[0] is dest or len(dest["items"]) >= MAX_ITEMS:
            return
        f[0]["items"].pop(f[1])
        dest["items"].insert(0, f[2])
        self._changed()
