"""Right-click menu test (developer tool), rendered offscreen - the menu is never shown.

Checks the layout (Pause, Chat and Quit on top; Minigames, Cosmetics and Settings as
sections that fold open, one at a time), that a click on a game or action closes the menu
and does it, that a click on a setting toggles it and keeps the menu open with the new
state, the Cat Pass locks (games, skins, hats), the first-time game explanation, and
keyboard use.  No game is started on screen (that's games_ui_test.py).
Also Settings -> Name... (the cat's name in the chat, the menu, the tray and the AI's prompt),
the chat window's edges, fullscreen and hamburger menu, and its message box (Enter / Shift+Enter,
attached files and pictures) - the chat is never shown either.
Doesn't touch real settings ("Start with Windows" is only checked, not toggled).
Saves build/preview/menu_closed.png, menu_open.png, menu_cosmetics.png.
Usage:  python tools/menu_test.py
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "0")

from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtGui import QKeyEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pixelcat.desktop import win32  # noqa: E402
from pixelcat.logsetup import setup_logging  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, info: str = "") -> None:
    results.append((name, ok, info))
    print(("PASS " if ok else "FAIL ") + name + (f"  ({info})" if info else ""), flush=True)


def name_and_chat_checks(pet, m, row) -> None:  # type: ignore[no-untyped-def]  # noqa: C901
    """Settings -> Name... and the chat's size / fullscreen (nothing is shown on screen)."""
    from PySide6.QtCore import QPoint, QPointF
    from PySide6.QtGui import QMouseEvent

    from pixelcat import naming, persistence
    from pixelcat.llm.prompt import build_system_prompt
    from pixelcat.sprites import pixelfont
    from pixelcat.ui.chat import ChatWindow

    chat = pet._ensure_chat()
    dialogs: list = []
    pet._show_amount_dialog = dialogs.append                  # type: ignore[method-assign]   (not shown)
    m.close = lambda: None                                     # type: ignore[method-assign]
    m.expanded = {"settings"}
    m.items = pet._menu_items()
    m._layout()
    m._activate(row("set_name"))
    dlg = dialogs[-1] if dialogs else None
    check("Settings -> Name... asks for the name", dlg is not None and dlg.field.text() == "")
    for bad in ("<b>Mochi</b>", "--- ..."):
        dlg.field.setText(bad)
        dlg._save()
        check(f"a name like {bad!r} is refused with a reason (the old name stays)",
              naming.custom() == "" and dlg.status.text() != "" and pet.saved.cat_name == "", dlg.status.text())
    check("at most 20 characters (the field stops there, too)", naming.check("A" * 21)[1] != ""
          and dlg.field.maxLength() == 20 and naming.check("Müsli Ü")[0] == "Müsli Ü")
    dlg.field.setText("  Mochi  ")
    dlg._save()
    m.items = pet._menu_items()
    item = next(c for it in m.items for c in it.children if c.key == "set_name")
    tray = {a.text() for a in pet.tray.menu.actions()}
    check("'Mochi': saved, and the menu title, the Name item and the tray say so",
          pet.saved.cat_name == "Mochi" and m.title == "MOCHI" and item.note == "MOCHI"
          and {"Find Mochi", "Quit Mochi"} <= tray, f"{m.title} {item.note} {sorted(tray)}")
    chat._flush()
    shown = chat.view.toPlainText()
    check("the chat: 'Mochi' above its messages, 'Talk to Mochi…'; the window keeps the app's name",
          "🐱 Mochi" in shown and "🐱 cat" not in shown and chat.windowTitle() == "Pixel Cat Chat"
          and chat.input.placeholderText().startswith("Talk to Mochi…"), f"{chat.windowTitle()!r} {shown[:40]!r}")
    check("the AI is told its name (and is 'Pixel' without one)",
          build_system_prompt([], naming.ai()).startswith("You are Mochi, a tiny")
          and build_system_prompt([]).startswith("You are Pixel, a tiny"))
    check("a renamed cat gets a fresh Copilot session with the next message", pet._copilot_stale is True)
    pet._copilot_stale = False
    check("the name stays on this PC: not part of an exported progress file",
          "cat_name" not in persistence.progress_of(pet.saved))
    st = persistence._from_dict({"cat_name": 5, "chat_size": "big", "chat_full": "yes"})
    check("a damaged save gives no name, the usual chat size and no fullscreen",
          st.cat_name == "" and st.chat_size == [] and st.chat_full is False)
    check("the pixel font draws accented letters as the plain letter (a cat called Müsli)",
          pixelfont.glyph("ü") == pixelfont.glyph("U") and pixelfont.glyph("é") == pixelfont.glyph("E"))
    u = chat.u
    btns = chat._buttons()
    check("the title bar: the hamburger and the chat history top left; new chat, minimize, fullscreen, close top "
          "right (no overlap)",
          btns["menu"].x() < 8 * u and btns["menu"].y() < 6 * u and btns["menu"].right() < btns["history"].x()
          and btns["history"].right() < btns["new"].x()
          and btns["new"].right() < btns["min"].x() < btns["full"].x() < btns["close"].x()
          and btns["close"].right() < chat.width() and all(r.bottom() < 14 * u for r in btns.values()),
          str({k: (r.x(), r.y()) for k, r in btns.items()}))

    def click(key: str) -> None:
        chat.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(btns[key].center()),
                                         QPointF(chat.mapToGlobal(btns[key].center())), Qt.MouseButton.LeftButton,
                                         Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))

    click("history")
    shown = chat.history_shown
    click("history")
    check("...its history button opens the chat history and goes back to the chat", shown and not chat.history_shown)
    opened: list = []
    real_popup = pet.chat_menu.popup_near
    pet.chat_menu.popup_near = lambda *a, **k: opened.append(a)    # type: ignore[method-assign]   (not shown)
    chat.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(btns["menu"].center()),
                                     QPointF(chat.mapToGlobal(btns["menu"].center())), Qt.MouseButton.LeftButton,
                                     Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    keys = [it.key for it in pet.chat_menu.items]
    settings = next(it for it in pet._menu_items() if it.key == "settings")
    check("the hamburger opens the menu: new chat, history, work mode, long-term tasks, connections, skills, "
          "fullscreen, side panels - then every setting", len(opened) == 1 and keys[:8] == [
              "chat:new", "chat:history", "chat:work", "chat:tasks", "chat:conns", "chat:skills", "chat:full",
              "chat:panels"]
          and keys[8:] == [c.key for c in settings.children] and pet.chat_menu.items[8].separator_before,
          str(keys[:9]))
    pet.chat_menu.popup_near = real_popup                           # type: ignore[method-assign]
    quiet = pet.quiet
    pet._on_chat_menu("quiet")
    check("a setting in it works like in the cat's menu", pet.quiet != quiet)
    pet._on_chat_menu("quiet")
    pet.set_cat_name("")
    tray = {a.text() for a in pet.tray.menu.actions()}
    chat._flush()
    check("an empty name: back to Pixel Cat everywhere", m.title == "PIXEL CAT"
          and {"Find my cat", "Quit Pixel Cat"} <= tray and "🐱 cat" in chat.view.toPlainText()
          and pet.saved.cat_name == "" and chat.input.placeholderText().startswith("Talk to the cat…"),
          chat.input.placeholderText())

    # ---- the chat's edges and fullscreen (the window is never shown; its geometry still works)
    chat.apply_scale(2)
    area = chat._screen_area(QPoint(200, 200))
    chat.setGeometry(area.left() + 100, area.top() + 100, *chat._want_size())
    check("the chat starts at its usual size (175 x 225 art pixels)", (chat.width(), chat.height()) == (350, 450),
          f"{chat.width()}x{chat.height()}")

    def drag(side: str, local: QPoint, dx: int, dy: int) -> None:
        g = chat._grips[side]
        start = g.mapToGlobal(local)
        btn, none = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
        mods = Qt.KeyboardModifier.NoModifier
        g.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(local), QPointF(start), btn, btn, mods))
        for i in (1, 2):
            to = QPointF(start.x() + dx * i / 2, start.y() + dy * i / 2)
            g.mouseMoveEvent(QMouseEvent(QEvent.Type.MouseMove, QPointF(local), to, none, btn, mods))
        g.mouseReleaseEvent(QMouseEvent(QEvent.Type.MouseButtonRelease, QPointF(local), QPointF(start.x() + dx,
                                        start.y() + dy), btn, none, mods))

    x0 = chat.x()
    drag("r", QPoint(2, 200), 100, 0)
    check("dragging the right edge makes it wider (saved in art pixels)", chat.width() == 450 and chat.x() == x0
          and pet.saved.chat_size == [225.0, 225.0], f"{chat.width()} {pet.saved.chat_size}")
    drag("l", QPoint(2, chat.height() - 4), -40, 30)
    check("near a corner both ways: the bottom-left corner", (chat.x(), chat.width(), chat.height()) ==
          (x0 - 40, 490, 480), f"{chat.x() - x0} {chat.width()}x{chat.height()}")
    g = chat._grips["r"]
    g.mouseMoveEvent(QMouseEvent(QEvent.Type.MouseMove, QPointF(2, 3), g.mapToGlobal(QPointF(2, 3)),
                                 Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
    check("the edges show resize arrows (diagonal at a corner)", g.cursor().shape() == Qt.CursorShape.SizeBDiagCursor
          and chat._grips["b"].cursor().shape() == Qt.CursorShape.SizeVerCursor and chat.cursor().shape() ==
          Qt.CursorShape.ArrowCursor)
    drag("b", QPoint(200, 2), 0, -2000)
    drag("r", QPoint(2, 200), -2000, 0)
    check("never smaller than 150 x 160 art pixels", (chat.width(), chat.height()) ==
          (max(300, chat.minimumWidth()), max(320, chat.minimumHeight())), f"{chat.width()}x{chat.height()}")
    drag("r", QPoint(2, 200), 60, 0)
    size = chat.size_u
    chat.apply_scale(3)
    check("its size follows the scale (another DPI, Settings -> Size)", (chat.width(), chat.height()) ==
          chat._want_size() and abs(chat.width() - min(round(size[0] * 3), chat._screen_area().width())) <= 1,
          f"{chat.width()}x{chat.height()} for {size}")
    chat.apply_scale(2)
    before = chat.geometry()
    chat.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(chat._full_rect().center()),
                                     QPointF(chat.mapToGlobal(chat._full_rect().center())), Qt.MouseButton.LeftButton,
                                     Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    full_area = chat._screen_area()
    check("the fullscreen button fills the screen's work area (the taskbar stays visible; saved)",
          chat.is_full and chat.geometry() == full_area and pet.saved.chat_full is True
          and not any(gr.isVisibleTo(chat) for gr in chat._grips.values()), f"{chat.geometry()} vs {full_area}")
    chat.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(60, 8), QPointF(chat.mapToGlobal(
        QPoint(60, 8))), Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    check("fullscreen can't be dragged around", chat._drag is None)
    chat.mouseDoubleClickEvent(QMouseEvent(QEvent.Type.MouseButtonDblClick, QPointF(60, 8), QPointF(chat.mapToGlobal(
        QPoint(60, 8))), Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    check("a double click on the title goes back: same size and place as before", not chat.is_full
          and chat.geometry() == before and pet.saved.chat_full is False and all(gr.isVisibleTo(chat) for gr in
                                                                                chat._grips.values()),
          f"{chat.geometry()} vs {before}")
    chat.mouseDoubleClickEvent(QMouseEvent(QEvent.Type.MouseButtonDblClick, QPointF(60, 8), QPointF(chat.mapToGlobal(
        QPoint(60, 8))), Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    check("...and a double click on the title goes fullscreen", chat.is_full)
    chat.set_fullscreen(False)
    other = ChatWindow(pet.sprites)
    other.set_layout([200, 250], False)
    odd = ChatWindow(pet.sprites)
    odd.set_layout("nonsense", False)
    small = ChatWindow(pet.sprites)
    small.set_layout([10, 10], True)
    check("a saved size opens like that; nonsense gives the usual size; fullscreen is remembered",
          (other.width(), other.height()) == (400, 500) and (odd.width(), odd.height()) == (350, 450)
          and small.size_u == ChatWindow.MIN_U and small.is_full)
    for w in (other, odd, small):
        w.deleteLater()


def history_and_effort_checks(pet) -> None:  # type: ignore[no-untyped-def]  # noqa: C901 - linear checks
    """The chat history (its own folder in build\\, never the real one) and the chat's effort."""
    import shutil

    from PySide6.QtCore import QUrl

    from pixelcat import chats as chats_mod
    from pixelcat.chats import ChatStore

    folder = ROOT / "build" / "chathisttest"
    shutil.rmtree(folder, ignore_errors=True)
    pet.chats = ChatStore(folder)
    chat = pet._ensure_chat()
    chat.hide_history()
    pet.new_chat()
    pet.history[:] = [
        {"role": "user", "content": "Plan my trip to Rome please"},
        {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "look_at_screen", "arguments": {}}}],
         "raw": [{"type": "thinking", "signature": "abc"}]},
        {"role": "tool", "content": "Screenshot of the screen.", "tool_name": "look_at_screen", "images": ["iVBORw0"]},
        {"role": "assistant", "content": "Here is your Rome plan: the Colosseum first."}]
    chat.add("user", "Plan my trip to Rome please")
    chat.add("info", "👀 Looked at the screen")
    chat.add("cat", "Here is your Rome plan: the Colosseum first.")
    pet.chat_effort = "high"
    pet._store_chat()
    idx = pet.chats.index()
    files = list(folder.glob("*.chat"))
    raw = files[0].read_bytes() if files else b""
    check("a chat is saved: titled with its first request, summed up ('please' gone), the effort with it",
          len(idx) == 1 and idx[0].title == "Plan my trip to Rome" and idx[0].count == 1 and len(files) == 1,
          str(idx[:1]))
    from pixelcat.chats import summarize

    titles = [summarize(t) for t in (
        "Hey can you please open Notepad and write a packing list for a weekend trip",
        "Kannst du bitte meinem Freund in Teams antworten?", "Hi! Could you draw a house in Paint for me? Thanks",
        "What can you do?", "how do I reset my password on https://www.example.com/account?id=4",
        "Mrrp\n\n[Attached file: notes.txt]\nBuy milk")]
    check("chat titles sum the request up: no greetings or 'can you please', cut at a word (not after 'for a'), "
          "links as their site, questions keep their '?', attachments left out",
          titles == ["Open Notepad and write a packing list…", "Meinem Freund in Teams antworten",
                     "Draw a house in Paint", "What can you do?", "How do I reset my password on example.com",
                     "Mrrp"], str(titles))
    check("...encrypted (the file doesn't show what was said)", raw and b"Rome" not in raw and "Rome".encode(
        "utf-16-le") not in raw)
    cid = idx[0].id
    data = pet.chats.load(cid) or {}
    hist = data.get("history") or []
    check("...without screenshots or a model's replay blocks; the greeting isn't kept",
          len(hist) == 4 and "images" not in hist[2] and "not kept" in hist[2]["content"] and "raw" not in hist[1]
          and data.get("chat_effort") == "high" and [m[0] for m in data.get("msgs", [])] == ["user", "info", "cat"])
    pet._store_chat()
    check("an unchanged chat isn't written again", files[0].read_bytes() == raw)
    pet.new_chat()
    check("a new chat: the old one stays saved, the effort goes back to the default",
          pet.history == [] and pet._chat_id is None and pet.chat_effort is None and len(pet.chats.index()) == 1)
    pet._on_chat_menu("chat:history")
    shown = chat.hist_view.toPlainText()
    check("Menu -> Chat history shows the saved chats (title, when, how many messages)",
          chat.history_shown and "Plan my trip to Rome" in shown and "1 message" in shown
          and "Your chats" in shown and not chat.view.isVisibleTo(chat), shown[:120])
    chat.hist_search.setText("colosseum")
    found = "Plan my trip" in chat.hist_view.toPlainText()
    chat.hist_search.setText("zebra")
    check("search finds a chat by what was said in it", found and "No chat matches" in chat.hist_view.toPlainText())
    chat.hist_search.setText("")
    chat._history_link(QUrl(f"open:{cid}"))
    check("clicking a chat reopens it: the messages, what the AI remembers, its effort",
          pet._chat_id == cid and len(pet.history) == 4 and pet.chat_effort == "high" and not chat.history_shown
          and [m.role for m in chat.msgs][:3] == ["user", "info", "cat"] and "remember it" in chat.msgs[-1].text,
          str([(m.role, m.text[:30]) for m in chat.msgs]))
    before = files[0].read_bytes()
    pet._store_chat()
    check("only opening it doesn't change it (it keeps its place in the list)", files[0].read_bytes() == before)
    pet.history.append({"role": "user", "content": "And Florence?"})
    chat.add("user", "And Florence?")
    pet._store_chat()
    idx = pet.chats.index()
    check("talking on: the same chat is updated, not a new one", len(idx) == 1 and idx[0].id == cid
          and idx[0].count == 2)
    pet.new_chat()
    pet.history[:] = [{"role": "user", "content": "What's 2+2?"}, {"role": "assistant", "content": "4"}]
    chat.add("user", "What's 2+2?")
    chat.add("cat", "4")
    pet._store_chat()
    cid2 = pet._chat_id
    idx = pet.chats.index()
    check("a second chat: the newest first", [i.id for i in idx] == [cid2, cid])
    pet._local_command("/history")
    chat._history_link(QUrl(f"del:{cid}"))
    asked = "delete?" in chat.hist_view.toPlainText() and len(pet.chats.index()) == 2
    chat._history_link(QUrl(f"del:{cid}:yes"))
    check("/history; delete asks once more, then the chat is gone (the open one stays)",
          chat.history_shown and asked and [i.id for i in pet.chats.index()] == [cid2] and pet._chat_id == cid2)
    chat._history_link(QUrl(f"del:{cid2}"))
    chat._history_link(QUrl(f"del:{cid2}:yes"))
    check("deleting the open chat starts a fresh one", pet.chats.index() == [] and pet.history == []
          and pet._chat_id is None and chat.history_shown and "No saved chats yet" in chat.hist_view.toPlainText())
    for q in ("One?", "Two?"):
        pet.new_chat()
        pet.history[:] = [{"role": "user", "content": q}]
        pet._store_chat()
    chat.show_history(pet._history_items(), pet._chat_id)
    chat._history_link(QUrl("delall:ask"))
    asked = "Delete all 2 saved chats?" in chat.hist_view.toPlainText()
    chat._history_link(QUrl("delall:yes"))
    check("delete all: asks first, then every chat (and the open one) is gone",
          asked and pet.chats.index() == [] and not list(folder.glob("*.chat")) and pet.history == [])
    chat._history_link(QUrl("back:"))
    keep = chats_mod.KEEP
    chats_mod.KEEP = 3
    try:
        ids = []
        for n in range(5):
            cid_n = f"20200101-00000{n}-ab{n:02x}"
            ids.append(cid_n)
            pet.chats.save({"id": cid_n, "created": 0, "msgs": [["user", f"chat {n}"]],
                            "history": [{"role": "user", "content": f"chat {n}"}], "model": ""})
            time.sleep(0.01)
        left = [i.id for i in pet.chats.index()]
    finally:
        chats_mod.KEEP = keep
    check("only the newest are kept (the oldest chats are deleted)", left == ids[:1:-1]
          and len(list(folder.glob("*.chat"))) == 3, str(left))
    (folder / "index.dat").write_bytes(b"broken")
    check("a damaged list is rebuilt from the chats", sorted(i.id for i in pet.chats.index()) == sorted(left))
    pet.chats.save({"id": "20200102-000000-abcd", "created": 0, "msgs": [["user", "hi"]],
                    "history": [{"role": "user", "content": "hi"}], "model": "anthropic:claude-gone",
                    "chat_model": "anthropic:claude-gone"})
    real_auth = pet._ext_auth
    pet._ext_auth = lambda p: ""                     # type: ignore[method-assign]   (nothing connected)
    pet.open_saved_chat("20200102-000000-abcd")
    pet._ext_auth = real_auth                        # type: ignore[method-assign]
    check("a chat whose model isn't there any more opens with the default model (and says so)",
          pet.chat_model is None and "isn't available" in chat.msgs[-1].text, chat.msgs[-1].text)
    pet.chats.delete_all()
    pet.new_chat()

    # ---- effort, from the chat's model button
    def effort_menu():  # type: ignore[no-untyped-def]
        return pet._model_menu_items()[-1]

    real_model = pet.cfg.model
    pet.cfg.model = "qwen3.5:35b-a3b"                # (a local default, whatever this PC uses)
    m = effort_menu()
    check("the model button's menu has Effort: Default + Low/Medium/High for a local model (what each does)",
          m.key == "chateffort" and [c.key for c in m.children] == [
              "chateffort:default", "chateffort:low", "chateffort:medium", "chateffort:high"]
          and m.children[1].note == "NO THINKING" and m.children[0].checked, str([c.label for c in m.children]))
    pet._on_model_menu("chateffort:high")
    check("High: this chat always thinks; the button shows it", pet.chat_effort == "high" and pet._think_now() is True
          and chat.model_btn.text().endswith("· HIGH ▾") and chat._model_temp and effort_menu().children[3].checked,
          chat.model_btn.text())
    pet._on_model_menu("chateffort:low")
    low = pet._think_now()
    pet._on_model_menu("chateffort:medium")
    pet.history[:] = [{"role": "user", "content": "hi"}]
    planning = pet._think_now()
    pet.history.append({"role": "user", "content": "[tool result for wait] ok", "_tool": True})
    routine = pet._think_now()
    check("Low never thinks; Medium thinks when planning, not for routine steps",
          low is False and planning is True and routine is False)
    pet._on_model_menu("chateffort:default")
    check("Default goes back", pet.chat_effort is None and not chat._model_temp)
    pet._ext_p("anthropic")["models"] = [{"id": "claude-t", "name": "Claude T", "effort": ["low", "medium", "high"]},
                                         {"id": "claude-n", "name": "Claude N", "effort": []}]
    pet._ext_p("copilot")["models"] = [{"id": "gpt-c", "name": "GPT C", "efforts": ["low", "medium", "high", "xhigh"]}]
    looks = {}
    for tag in ("anthropic:claude-t", "anthropic:claude-n", "copilot:gpt-c", "openai:gpt-o"):
        pet.chat_model = tag
        looks[tag] = [c.key.split(":")[1] for c in effort_menu().children]
    check("online models: only the levels the model has", looks == {
        "anthropic:claude-t": ["default", "low", "medium", "high"], "anthropic:claude-n": ["none"],
        "copilot:gpt-c": ["default", "low", "medium", "high", "xhigh"],
        "openai:gpt-o": ["default", "low", "medium", "high", "xhigh", "max"]}, str(looks))
    pet.chat_model = "anthropic:claude-t"
    pet.saved.ext_settings["thinking"] = False
    pet.saved.ext_settings["effort"] = "low"
    base = pet._ext_think_effort()
    pet._local_command("/effort max")
    refused = pet.chat_effort is None and "low, medium, high" in chat.msgs[-1].text
    pet._local_command("/effort high")
    check("an online model gets this chat's effort (thinking on); /effort sets it, only to levels it has",
          base == (False, "low") and refused and pet._ext_think_effort() == (True, "high"), chat.msgs[-1].text)
    pet.saved.ext_settings.pop("thinking")
    pet.saved.ext_settings.pop("effort")
    pet.chat_model = None
    pet.new_chat()
    pet.cfg.model = real_model
    check("a new chat starts with the default effort", pet.chat_effort is None)
    shutil.rmtree(folder, ignore_errors=True)


def background_checks(pet, m, row) -> None:  # type: ignore[no-untyped-def]
    """Settings -> Work in the background, the chat's Background chip, /background, and that the user
    is always told when the AI starts working in the background or the foreground."""
    from pixelcat.llm.agent import BROWSER
    from pixelcat.llm.prompt import build_system_prompt
    from pixelcat.llm.tools import ToolSpec

    chat = pet._ensure_chat()
    was = pet.saved.background_mode
    pet._copilot_stale = False
    m._activate(row("bgmode"))
    now = next(c for it in m.items for c in it.children if c.key == "bgmode")
    check("'Work in the background' toggles background mode, the menu shows it, the chat's ghost too, and Copilot "
          "gets a fresh session (its prompt names the mode)",
          pet.saved.background_mode != was and now.checked == pet.saved.background_mode
          and chat.background == pet.saved.background_mode and pet._copilot_stale is True)
    m._activate(row("bgmode"))
    chat.bg_btn.click()
    ghost = pet.saved.background_mode
    pet._local_command("/background off")
    check("the Background chip under the message box and /background switch it", ghost is True
          and chat.bg_btn.isChecked() is False and pet.saved.background_mode is False and not chat.background)
    check("the AI is told which mode each request starts in",
          "start of each request: BACKGROUND" in build_system_prompt(["work_mode"], "Pixel", True)
          and "start of each request: foreground" in build_system_prompt(["work_mode"], "Pixel", False))

    told: list[str] = []
    real_tray, real_next = pet._tray_message, pet._next_call
    pet._tray_message = lambda title, text, *_a: told.append(text)  # type: ignore[method-assign]
    pet._next_call = lambda: None                                     # type: ignore[method-assign]
    hist = list(pet.history)

    def spec(name: str, group: str = "desktop") -> ToolSpec:
        return ToolSpec(name, "", {}, [], "soft", lambda a: "ok", lambda a: name, group=group)

    pet.saved.background_mode = True
    pet._begin_task()
    pet._execute(spec("click"), {"_hwnd": 1234})
    pet._execute(spec("type_text"), {"_hwnd": 1234})
    first = list(told)
    pet._execute(spec("work_mode", ""), {"mode": "foreground"})
    pet._tool_work_mode("foreground", "the user wants to watch")
    pet._execute(spec("press_keys"), {"_hwnd": 1234})
    pet._execute(spec("click"), {"_hwnd": BROWSER})
    pet._execute(spec("get_time", ""), {})
    check("background mode: one notice when the work starts (not for every step); switching to the foreground and "
          "back into the cat's browser: a notice each time (chat + Windows notification)",
          len(first) == 1 and first[0].startswith("👻") and len(told) == 3 and told[1].startswith("🖱️")
          and "the user wants to watch" in told[1] and told[2].startswith("👻")
          and sum(1 for x in chat.msgs if x.text in told) >= 3, str(told))
    pet.agent._field = (1234, None)                                   # type: ignore[assignment]
    pet._end_task()
    pet.saved.background_mode = False
    told.clear()
    pet._begin_task()
    background_at_start = pet.agent.background
    pet._execute(spec("scroll"), {"_hwnd": 1234})
    check("a task ends: its typing target is forgotten; the next one starts in the user's mode again",
          pet.agent._field is None and background_at_start is False and len(told) == 1 and told[0].startswith("🖱️"))
    pet._end_task()
    pet._tray_message, pet._next_call = real_tray, real_next          # type: ignore[method-assign]
    pet.history[:] = hist


def foreground_ask_checks(pet) -> None:  # type: ignore[no-untyped-def]  # noqa: C901 - linear checks
    """Something can't be done in the background: the cat waits and asks the user for the foreground
    (a card + a notification), even in auto mode; yes -> it switches and does it there; no -> the AI
    stays in the background (and isn't asked again in that request).  No real input happens."""
    from pixelcat.llm.agent import NeedsForeground
    from pixelcat.llm.tools import ToolSpec

    chat = pet._ensure_chat()
    told: list[str] = []
    sent: list[int] = []
    real_tray, real_request, real_show = pet._tray_message, pet._request, pet._show_chat_quietly
    pet._tray_message = lambda title, text, *_a: told.append(text)  # type: ignore[method-assign]
    pet._request = lambda: sent.append(1)                            # type: ignore[method-assign]  (no model)
    pet._show_chat_quietly = lambda: None                            # type: ignore[method-assign]  (never shown)
    runs: list[str] = []

    def probe(a: dict) -> str:
        runs.append("bg" if pet.agent.background else "fg")
        if pet.agent.background:
            raise NeedsForeground("Teams' message box only takes real typing - nothing was typed. Its web version "
                                  "works in the background.", "The message box in Teams only takes real typing.")
        return f"typed {a.get('text')} in the foreground"

    pet.toolbox.specs["fg_probe"] = ToolSpec("fg_probe", "", {"text": {"type": "string"}}, [], "soft", probe,
                                             lambda a: "type into Teams", group="desktop")
    hist = list(pet.history)
    was_auto, was_bg = pet.saved.auto_mode, pet.saved.background_mode

    def results() -> list[str]:
        return [str(m.get("content")) for m in pet.history if m.get("tool_name") == "fg_probe"
                or m.get("tool_name") == "work_mode"]

    def call(name: str, args: dict) -> None:
        pet._pending_calls = [{"name": name, "arguments": args}]
        pet._had_results = False
        pet._next_call()

    try:
        pet.saved.auto_mode, pet.saved.background_mode = True, True
        pet.history.clear()
        pet._begin_task()
        call("fg_probe", {"text": "hi"})
        card = chat.choice_label.text() if chat._choice_cb is not None else ""
        check("can't be done in the background: the cat waits and asks for the foreground (card + notification), "
              "even in auto mode - the AI gets nothing yet",
              "I need your mouse and keyboard" in card and "only takes real typing" in card
              and [b.text() for b in chat._choice_btns] == ["YES, FOREGROUND", "NO, STAY IN THE BACKGROUND"]
              and any("May I use your mouse and keyboard" in t for t in told) and results() == [] and not sent
              and runs == ["bg"] and pet._task_active and not chat.isVisible(), card[:120])
        chat._chose("yes")
        res = results()
        check("YES: it switches to the foreground (the user is told), does that step there, and the AI gets the "
              "result - with a reminder to switch back afterwards",
              runs == ["bg", "fg"] and pet.agent.background is False and any(t.startswith("🖱️ Working in the "
              "foreground") for t in told) and len(res) == 1 and res[0].startswith("typed hi in the foreground")
              and "work_mode background" in res[0] and sent == [1], str(res))
        pet._end_task()

        runs.clear()
        pet.history.clear()
        pet._begin_task()
        call("fg_probe", {"text": "x"})
        chat._chose("no")
        call("fg_probe", {"text": "y"})
        res = results()
        check("NO: the AI is told to stay in the background (with the tips); asked once per request - the next "
              "such step gets the same answer without a card",
              pet.agent.background is True and len(res) == 2 and "said NO" in res[0] and "web version" in res[0]
              and "already said NO" in res[1] and chat._choice_cb is None and runs == ["bg", "bg"], str(res))
        pet._end_task()

        pet.history.clear()
        pet._begin_task()
        call("work_mode", {"mode": "foreground", "reason": "to show you the slides"})
        asked = chat._choice_cb is not None and "to show you the slides" in chat.choice_label.text()
        chat._chose("yes")
        res = results()
        pet._end_task()
        pet.history.clear()
        pet._begin_task()
        call("work_mode", {"mode": "foreground", "reason": "you asked to watch", "user_asked": True})
        check("work_mode foreground on the AI's own also asks first; when the user's request asked for it, it just "
              "switches (and tells the user)", asked and "the user agreed" in res[0] and chat._choice_cb is None
              and pet.agent.background is False and "Working in the foreground now" in results()[-1], str(res))
        pet._end_task()

        pet.history.clear()
        pet._begin_task()
        call("fg_probe", {"text": "z"})
        waiting = chat._choice_cb is not None
        pet._cancel_chat()
        check("STOP while it waits: the question goes away and nothing runs",
              waiting and chat._choice_cb is None and not chat.choice.isVisibleTo(chat) and not pet._task_active)
    finally:
        pet.toolbox.specs.pop("fg_probe", None)
        pet._tray_message, pet._request = real_tray, real_request    # type: ignore[method-assign]
        pet._show_chat_quietly = real_show                           # type: ignore[method-assign]
        pet.saved.auto_mode, pet.saved.background_mode = was_auto, was_bg
        pet.history[:] = hist


def composer_checks(pet) -> None:  # type: ignore[no-untyped-def]
    """The message box: Enter sends, Shift+Enter starts a new line; files and pictures go to the AI
    with the message (and stay when screenshots are cleaned up).  No model is asked."""
    import shutil

    from PySide6.QtGui import QColor, QImage

    chat = pet._ensure_chat()
    pet.new_chat()
    real_request = pet._request
    pet._request = lambda *a, **k: None                       # type: ignore[method-assign]
    box = chat.input

    def key(k: Qt.Key, mods: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier) -> None:
        box.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, k, mods, "\r"))

    box.setText("first line")
    one = box.height()
    key(Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    box.insertPlainText("second line")
    check("Shift+Enter starts a new line (nothing is sent) and the box grows with it",
          box.text() == "first line\nsecond line" and pet.history == [] and box.height() > one,
          f"{box.text()!r} {one} -> {box.height()}")
    key(Qt.Key.Key_Return)
    check("Enter sends both lines; the box is empty and one line high again",
          [m.get("content") for m in pet.history] == ["first line\nsecond line"] and box.text() == ""
          and box.height() == one, f"{pet.history[-1:]} {box.height()}")
    pet._end_task()

    folder = ROOT / "build" / "composertest"
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    (folder / "notes.txt").write_text("Buy milk\nCall Anna", encoding="utf-8")
    (folder / "blob.bin").write_bytes(b"MZ\x00\x00binary")
    (folder / "empty.md").write_text("", encoding="utf-8")
    errors = len([m for m in chat.msgs if m.role == "error"])
    chat.add_files([str(folder / "notes.txt"), str(folder / "blob.bin"), str(folder / "empty.md")])
    img = QImage(40, 30, QImage.Format.Format_RGB32)
    img.fill(QColor(200, 60, 60))
    chat._paste_image(img)
    said = [m.text for m in chat.msgs if m.role == "error"][errors:]
    check("+ / drop / paste: a text file and a picture are attached; a binary or empty file says why",
          [a.kind for a in chat.attachments] == ["text", "image"] and len(said) == 2
          and "isn't a text file" in said[0] and "is empty" in said[1] and chat.files_row.isVisibleTo(chat), str(said))
    chat._remove_file(5)
    chat.add_files([str(folder / "notes.txt")])
    chat._remove_file(2)
    check("a file chip's ✕ removes it", [a.name for a in chat.attachments] == ["notes.txt", "pasted picture.png"])
    box.setText("What's on my list?")
    key(Qt.Key.Key_Return)
    msg = pet.history[-1] if pet.history else {}
    content = str(msg.get("content", ""))
    check("sent: the AI gets the text, the file's content and the picture; the chat shows what was attached",
          content.startswith("What's on my list?") and "Buy milk\nCall Anna" in content
          and "[Attached picture: pasted picture.png]" in content and len(msg.get("images") or []) == 1
          and chat.attachments == [] and not chat.files_row.isVisibleTo(chat)
          and "📎 notes.txt" in chat.msgs[-1].text and "🖼 pasted picture.png" in chat.msgs[-1].text,
          content[:80])
    pet._tool_result("look_at_screen", "Screenshot of the screen.", ["iVBORw0KGgo="])
    pet._tool_result("look_at_screen", "Screenshot of the screen.", ["iVBORw0KGgo="])
    shots = [m for m in pet.history if m.get("images")]
    check("a new screenshot replaces the older ones, but the user's picture stays",
          len(shots) == 2 and shots[0] is msg and shots[1].get("role") in ("tool", "user")
          and shots[1] is pet.history[-1], str([(m.get("role"), len(m.get("images") or [])) for m in pet.history]))
    pet._end_task()
    chat.add_files([str(folder / "notes.txt")])
    box.setText("/help")
    key(Qt.Key.Key_Return)
    check("with a file attached, a /command is sent as a message (not run)",
          str(pet.history[-1].get("content", "")).startswith("/help\n\n[Attached file: notes.txt"))
    pet._end_task()
    pet._request = real_request                                # type: ignore[method-assign]
    pet.new_chat()
    shutil.rmtree(folder, ignore_errors=True)


def fullscreen_checks(pet) -> None:  # type: ignore[no-untyped-def]
    """Switching apps (taskbar thumbnails, Alt+Tab) shows full-monitor windows for a moment: the cat
    stays, and the chat never hides for a fullscreen app.  Nothing is shown on screen."""
    from pixelcat import app as appmod

    chat = pet._ensure_chat()
    chat.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    chat.show()
    real = (appmod.foreground_window, appmod.is_fullscreen_window, appmod.win32.window_pid,
            appmod.win32.notification_state, pet.overlay.hide, pet.overlay.reshow, pet._show_chat_quietly)
    fg = [0]
    shown: list[bool] = []
    try:
        appmod.foreground_window = lambda: fg[0]
        appmod.is_fullscreen_window = lambda h, r: h == 111
        appmod.win32.window_pid = lambda h: -1 if h in (111, 222) else real[2](h)
        appmod.win32.notification_state = lambda: 5            # (QUNS_ACCEPTS_NOTIFICATIONS: nothing special)
        pet.overlay.hide = lambda: None                         # type: ignore[method-assign]  (never on screen)
        pet.overlay.reshow = lambda: None                       # type: ignore[method-assign]
        fg[0] = 111
        pet._check_fullscreen()
        fg[0] = 222
        pet._check_fullscreen()
        check("a window covers the monitor for a moment (switching apps): the cat stays", not pet.hidden_fullscreen)
        fg[0] = 111
        pet._check_fullscreen()
        pet._check_fullscreen()
        check("a fullscreen app that stays (2 checks): the cat hides - the chat stays where it is",
              pet.hidden_fullscreen and chat.isVisible())
        chat.hide()
        pet._show_chat_quietly = lambda: shown.append(True)    # type: ignore[method-assign]
        real[6]()                                               # (the chat wants to show meanwhile: put off)
        check("...a chat that wants to show meanwhile waits", not shown and not chat.isVisible())
        fg[0] = 222
        pet._check_fullscreen()
        check("the fullscreen app is gone: the cat is back at once, the waiting chat shows (without taking the "
              "keyboard)", not pet.hidden_fullscreen and shown == [True])
    finally:
        appmod.foreground_window, appmod.is_fullscreen_window = real[0], real[1]
        appmod.win32.window_pid, appmod.win32.notification_state = real[2], real[3]
        pet.overlay.hide, pet.overlay.reshow, pet._show_chat_quietly = real[4], real[5], real[6]  # type: ignore
        pet.hidden_fullscreen, pet._fs_seen = False, None
        chat.hide()
        chat.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, False)


def side_panel_checks(pet) -> None:  # type: ignore[no-untyped-def]  # noqa: C901 - linear checks
    """The chat's side panels (music, usage, the workspace's files).  Windows' media info is a stand-in here -
    never the user's own music; nothing is opened on the PC; the chat is never shown on screen."""
    import dataclasses
    import shutil
    import subprocess

    from pixelcat.desktop.media import MediaWatcher, Track, app_name, fmt_time

    app = QApplication.instance()

    def pump(cond, timeout: float = 5.0) -> bool:  # type: ignore[no-untyped-def]
        end = time.time() + timeout
        while time.time() < end:
            app.processEvents()
            if cond():
                return True
            time.sleep(0.02)
        return bool(cond())

    names = [app_name(s) for s in ("SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify", "MSEdge", "Chrome",
                                   "308046B0AF4A39CB", "Microsoft.ZuneMusic_8wekyb3d8bbwe!Microsoft.ZuneMusic",
                                   "C:\\Apps\\Foo.exe")]
    check("music: the apps that play get the names people know", names == ["Spotify", "Edge", "Chrome", "Firefox",
                                                                           "Media Player", "Foo"], str(names))
    t = Track("s", "S", "Song", status="playing", position=10.0, duration=60.0, at=100.0)
    p = Track("s", "S", "Song", status="paused", position=10.0, duration=60.0, at=100.0)
    check("music: the time moves on while it plays (and stops at the end), not while paused; times read 1:05 / "
          "1:02:05", t.pos_now(105.0) == 15.0 and t.pos_now(500.0) == 60.0 and p.pos_now(105.0) == 10.0
          and fmt_time(65) == "1:05" and fmt_time(3725) == "1:02:05")

    spot = Track("spotify!x", "Spotify", "Broken Jazz", "Takuya Nakamura", "Shape The Future", "playing", 20.0, 263.0,
                 time.monotonic(), 1.0, frozenset({"pause", "next", "previous", "seek", "shuffle", "repeat"}), True,
                 "list", None, True)
    web = Track("Chrome", "Chrome", "Lo-fi beats", status="paused", can=frozenset({"play"}))

    class Fake:                                              # Windows' media sessions, played by the test
        def __init__(self) -> None:
            self.tracks = [spot, web]
            self.done: list[tuple] = []

        async def read(self):  # type: ignore[no-untyped-def]
            return [dataclasses.replace(x, at=time.monotonic()) for x in self.tracks]

        async def do(self, source, action, value):  # type: ignore[no-untyped-def]
            self.done.append((source, action, value))
            return True

    fake = Fake()
    got: list = []
    w = MediaWatcher(got.append, fake)
    w.set_active(True)
    pump(lambda: bool(got))
    w.command("spotify!x", "next")
    pump(lambda: fake.done)
    w.set_active(False)
    pump(lambda: w._thread is None)
    check("music: asked only while active (its thread ends after), the buttons go to the app that plays",
          bool(got) and got[-1][0].title == "Broken Jazz" and fake.done == [("spotify!x", "next", None)]
          and w._thread is None and not w.command("spotify!x", "next"), f"{len(got)} {fake.done}")

    chat = pet._ensure_chat()
    if chat.music.watcher is not None:
        chat.music.watcher.set_active(False)
        chat.music.watcher = None
    fake = Fake()
    chat.music.backend = fake
    chat.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    chat.set_fullscreen(False)
    chat.show()
    pump(lambda: False, 0.2)
    small = chat.panels_visible
    opened: list[str] = []
    real_menu, real_start, real_popen = pet._open_chat_menu, os.startfile, subprocess.Popen
    ws = ROOT / "build" / "paneltest"
    try:
        chat.set_fullscreen(True)
        pump(lambda: chat.panels_visible, 2)
        wide = chat.width() >= (chat.COLUMN_EM + 2 * chat.PANEL_MIN_EM) * chat.font_px + 16 * chat.u
        check("side panels: not in the small window; in fullscreen both sides, the conversation a column in the "
              "middle", not small and (chat.panels_visible or not wide) and (not wide or (
                  chat.left_panel.isVisible() and chat.right_panel.isVisible()
                  and chat.column.maximumWidth() == chat.COLUMN_EM * chat.font_px)),
              f"small={small} wide={wide} {chat.width()}")
        if not chat.panels_visible:
            return
        pump(lambda: chat.music.track is not None)
        mp = chat.music
        check("music panel: what plays (title, artist, the app - two apps play: it can switch), the time bar, "
              "the buttons", mp.track is not None and mp.song.text() == "Broken Jazz"
              and mp.artist.text() == "Takuya Nakamura" and mp.app_btn.text() == "Spotify ▸"
              and mp.seek.isEnabled() and mp.seek.maximum() == 263 and mp.btns["next"].isEnabled()
              and mp.btns["shuffle"].isVisible(), f"{mp.song.text()!r} {mp.app_btn.text()!r}")
        mp.btns["toggle"].click()
        mp.btns["next"].click()
        mp.seek.setValue(120)
        mp._seek_end()
        mp.btns["shuffle"].click()
        mp.btns["repeat"].click()
        pump(lambda: len(fake.done) >= 5)
        acts = [(a, v) for _s, a, v in fake.done]
        check("music buttons: play/pause, next, the time bar (2:00), shuffle off, repeat all -> this track - each "
              "to the app that plays", acts == [("toggle", None), ("next", None), ("seek", 120), ("shuffle", False),
                                                ("repeat", "track")] and all(s == "spotify!x" for s, _a, _v in fake.done),
              str(acts))
        mp.app_btn.click()
        check("...the app chip switches to the other app that plays", mp.track is not None and mp.track.app == "Chrome"
              and mp.btns["toggle"].isEnabled() and not mp.btns["next"].isEnabled())
        mp.source = None

        pet._update_usage_chip()
        keys = [it.key for it in chat.usage_panel.rows.items]
        ctx = next((it for it in chat.usage_panel.rows.items if it.key == "usage:ctx"), None)
        pet._open_chat_menu = lambda: opened.append("menu")       # type: ignore[method-assign]
        chat.usage_panel.rows.clicked.emit("usage:limits")
        check("usage panel: the usage button's list in view - the model, how full its context is (a bar), the "
              "limits; 'Limits and sign-in' opens the settings", "usage:model" in keys and ctx is not None
              and ctx.bar is not None and "usage:limits" in keys and opened == ["menu"]
              and chat.usage_panel.rows.height() > 30, str(keys))

        shutil.rmtree(ws, ignore_errors=True)
        (ws / "sub").mkdir(parents=True)
        (ws / "notes.txt").write_text("hello", encoding="utf-8")
        (ws / "tool.exe").write_bytes(b"MZ")
        (ws / "sub" / "b.md").write_text("# b", encoding="utf-8")
        chat.set_workspace(str(ws))
        fp = chat.files_panel
        model = fp.model
        root = model.index(str(ws)) if model is not None else None
        pump(lambda: model is not None and model.rowCount(root) == 3)
        listed = sorted(model.fileName(model.index(i, 0, root)) for i in range(model.rowCount(root))) if model else []
        check("file tree: work mode's folder (folders and files, read-only - nothing renamed or dropped in it)",
              listed == ["notes.txt", "sub", "tool.exe"] and fp.tree.isVisible() and not fp.hint.isVisible()
              and model.isReadOnly(), str(listed))
        calls: list = []
        os.startfile = lambda path, *a: calls.append(("open", str(path)))          # type: ignore[attr-defined]
        subprocess.Popen = lambda args, *a, **k: calls.append(("popen", list(args)))  # type: ignore[misc,assignment]
        chat._tree_action("open", str(ws / "notes.txt"))
        chat._tree_action("open", str(ws / "tool.exe"))
        chat._tree_action("attach", str(ws / "notes.txt"))
        attached = [a.name for a in chat.attachments]
        check("file tree: double click opens a file - a program is only shown in its folder, never run; 'Add to my "
              "message' attaches it", calls[:1] == [("open", str(ws / "notes.txt"))] and calls[1][0] == "popen"
              and calls[1][1][0] == "explorer" and "tool.exe" in calls[1][1][1] and attached == ["notes.txt"]
              and ("Open", "open") not in fp.actions_for(str(ws / "sub"), True), f"{calls} {attached}")
        chat._remove_file(0)
        from PySide6.QtGui import QColor, QImage

        big = QImage(2400, 1600, QImage.Format.Format_RGB32)
        big.fill(QColor(200, 90, 60))
        big.save(str(ws / "drawing.png"))
        chat.add_results([str(ws / "drawing.png"), str(ws / "notes.txt")], "Your drawing")
        chat._flush()
        page = chat._files_html(next(m.text for m in reversed(chat.msgs) if m.role == "files"), 2, 11)
        imgs = [k for k in chat._thumbs]
        thumb = next(iter(chat._thumbs.values()), None)
        check("result cards: a picture shows itself (a preview, read at the size shown - never the whole 2400x1600 "
              "picture), a click on it opens it; other files keep their plain card",
              page.count("<img ") == 1 and 'href="pcfile:open/' in page.split("<img ")[0][-60:]
              and thumb is not None and thumb.width() <= 150 * chat.u and thumb.height() <= 90 * chat.u
              and len(imgs) == 1, f"{page.count('<img ')} {thumb.size() if thumb is not None else None}")
        chat.set_workspace(None)
        check("...work mode off: no tree (its folder isn't watched any more), a hint to choose a folder",
              fp.model is None and fp.hint.isVisible() and not fp.tree.isVisible())

        pet._on_chat_menu("chat:panels")
        off = not chat.panels_visible and not chat.left_panel.isVisible() and not (
            chat.music.watcher is not None and chat.music.watcher.active)
        pet._on_chat_menu("chat:panels")
        on = chat.panels_visible and pet.saved.chat_panels
        chat.hide()
        check("☰ -> Side panels switches them off and on; hidden (or minimized), the music isn't asked for",
              off and on and not chat.music.watcher.active)
    finally:
        os.startfile, subprocess.Popen = real_start, real_popen   # type: ignore[attr-defined,misc]
        pet._open_chat_menu = real_menu                            # type: ignore[method-assign]
        chat.hide()
        chat.set_fullscreen(False)
        chat.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, False)
        if chat.music.watcher is not None:
            chat.music.watcher.set_active(False)
        shutil.rmtree(ws, ignore_errors=True)


def todo_checks(pet) -> None:  # type: ignore[no-untyped-def]  # noqa: C901 - linear checks
    """The user's own to-do list (the left side panel): global, the same in every chat; a task from another chat
    says so; the AI never sees it.  Nothing is saved to disk (``pet.save`` is a stand-in), never shown."""
    from pixelcat import persistence
    from pixelcat.llm.prompt import build_system_prompt
    from pixelcat.todos import TodoStore, clean

    broken = clean({"lists": [{"id": "a", "name": "", "items": [{"text": ""}, "x", {"text": " Milk ", "done": 1}]},
                              {"id": "a"}, 5], "current": "nope", "collapsed": "yes"})
    check("to-do data: broken parts dropped, at least one list, a list chosen, flags only when really set",
          len(broken["lists"]) == 1 and [i["text"] for i in broken["lists"][0]["items"]] == ["Milk"]
          and broken["lists"][0]["items"][0]["done"] is False and broken["current"] == "a"
          and broken["collapsed"] is False and clean(None)["lists"][0]["name"] == "My tasks")

    s = TodoStore({})
    a, b, c = (s.add(t, "chat-1") for t in ("one", "two", "three"))
    s.set_done(a["id"], True)
    order_done = [i["text"] for i in s.open_items()], [i["text"] for i in s.done_items()]
    s.set_done(a["id"], False)
    s.reorder([c["id"], a["id"], b["id"]])
    s.delete(b["id"])
    gone = [i["text"] for i in s.open_items()]
    s.undo()
    check("to-do store: done tasks leave the open ones (back at the end when undone), drag order kept, a delete "
          "can be undone (in its place)", order_done == (["two", "three"], ["one"])
          and gone == ["three", "one"] and [i["text"] for i in s.open_items()] == ["three", "one", "two"]
          and not s.can_undo, str(order_done))
    work = s.add_list("Work")
    s.move_to(c["id"], work["id"])
    s.set_done(a["id"], True)
    cleared = s.clear_done(s.lists[0]["id"])
    s.delete_list(work["id"])
    check("to-do lists: a new one is shown at once; tasks move between lists; Clear removes the done ones; deleting a "
          "list deletes its tasks (the last list is only emptied)", cleared == 1 and len(s.lists) == 1
          and [i["text"] for i in s.lists[0]["items"]] == ["two"] and s.data["current"] == s.lists[0]["id"])

    st = persistence._from_dict({"todos": "junk"})
    keep = persistence.SavedState()
    keep.todos = {"lists": [{"id": "x", "name": "L", "items": [{"id": "1", "text": "secret plan"}]}]}
    check("the save: the to-do lists are kept with the rest of the save, damaged ones start empty - never part of an "
          "exported progress file", st.todos == {} and persistence._from_dict(
              {"todos": keep.todos}).todos == keep.todos and "todos" not in persistence.progress_of(keep))

    chat = pet._ensure_chat()
    panel = chat.todo_panel
    store = pet.todo
    for lst in list(store.lists):
        store.delete_list(lst["id"])
    pet.new_chat()
    panel.set_chat(pet._chat_id or "", {})
    panel.add_edit.setText("Ask IT about the VPN")
    panel._add()
    first_chat = pet._chat_id
    it = store.open_items()[0] if store.open_items() else {}
    check("adding a task in the panel: it's in the one global store, remembers the chat it was written in (a new "
          "chat gets its id for it) - and the app's save holds it", it.get("text") == "Ask IT about the VPN"
          and bool(first_chat) and it.get("chat") == first_chat and panel.tag_of(it) is None
          and pet.saved.todos["lists"][0]["items"][0]["text"] == "Ask IT about the VPN", str(it))
    pet.new_chat()
    panel.set_chat(pet._chat_id or "", {first_chat: "Plan my trip to Lisbon"})
    tag = panel.tag_of(it)
    opened: list[str] = []
    real_open = pet.open_saved_chat
    pet.open_saved_chat = lambda cid: opened.append(cid)          # type: ignore[method-assign]
    chat.history_open.disconnect()
    chat.history_open.connect(pet.open_saved_chat)
    panel.item_action(it["id"], "chat", tag[1] if tag else "")
    pet.open_saved_chat = real_open                               # type: ignore[method-assign]
    chat.history_open.disconnect()
    chat.history_open.connect(pet.open_saved_chat)
    panel.set_chat(pet._chat_id or "", {})
    check("in another chat the same list shows - the task says where it came from (a click opens that chat); a chat "
          "that isn't in the history any more: 'from another chat'", store.open_items()[0]["id"] == it["id"]
          and tag == ("↪ from “Plan my trip to Lisbon”", first_chat) and opened == [first_chat]
          and panel.tag_of(it) == ("↪ from another chat", ""), f"{tag} {opened}")

    panel._sel = it["id"]
    panel.refresh()
    panel.d_note.setPlainText("Ticket #4711")
    panel._commit_note()
    panel.d_title.setText("Ask IT about the VPN certificate")
    panel._commit_title()
    panel.set_done(it["id"], True)
    done_view = panel.done_list.isVisible() or panel.done_list.count() == 1
    panel.delete(it["id"])
    undo_shown = not panel.undo_lbl.isHidden() and "Undo" in panel.undo_lbl.text()
    panel.undo()
    check("a task's details: title and notes are saved as you type, Done moves it to the done ones, Delete shows "
          "Undo - and Undo brings it back", store.find(it["id"]) is not None
          and store.find(it["id"])[2]["note"] == "Ticket #4711"
          and store.find(it["id"])[2]["text"] == "Ask IT about the VPN certificate" and done_view and undo_shown)
    panel.list_action("new")
    renaming = panel.name_edit.isVisibleTo(panel) and panel._renaming
    panel.name_edit.setText("Groceries")
    panel._name_done()
    names = [lst["name"] for lst in store.lists]
    panel.list_action("select", store.lists[0]["id"])
    store.set_flag("collapsed", True)
    folded = not panel.body.isVisibleTo(panel) and chat._left.stretch(0) == 0
    store.set_flag("collapsed", False)
    check("lists: New list opens its name for typing; the chip switches lists; the panel folds up to its title "
          "(the workspace tree gets the room)", bool(renaming) and names[-1] == "Groceries" and folded
          and panel.body.isVisibleTo(panel), str(names))
    prompt = build_system_prompt(pet.toolbox.names(), "Pixel", True, pet._prompt_extras())
    check("only for the user: the AI never sees it (not in the prompt, the tools or the chat's history)",
          "VPN certificate" not in prompt and not any("todo" in n for n in pet.toolbox.names())
          and "VPN certificate" not in str(pet.history))
    for lst in list(store.lists):
        store.delete_list(lst["id"])


def backdrop_checks(pet) -> None:  # type: ignore[no-untyped-def]  # noqa: C901 - linear checks
    """Settings -> Chat background: the pictures in every style, the chat's view, the user's own pictures (in
    build\\backdroptest - never the real data folder).  The chat is never shown on screen."""
    import shutil

    from PySide6.QtGui import QColor, QImage

    from pixelcat import persistence
    from pixelcat.ui import backdrops, theme

    test = ROOT / "build" / "backdroptest"
    shutil.rmtree(test, ignore_errors=True)
    test.mkdir(parents=True)
    real_dir = backdrops.own_dir
    backdrops.own_dir = lambda: test / "backgrounds"                    # type: ignore[assignment]
    chat = pet._ensure_chat()
    chat.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    chat.set_fullscreen(False)
    chat.resize(*chat._want_size())
    chat.show()
    app = QApplication.instance()
    before = (pet.saved.chat_bg, pet.saved.chat_bg_strength, theme.choice("style"))

    def corner(img: QImage) -> set[int]:
        """The colours along the view's left edge (no text there - the document keeps its margin)."""
        return {img.pixel(1, y) for y in range(img.height() // 2, img.height() - 2, 3)}

    def view_img() -> QImage:
        app.processEvents()
        return chat.view.viewport().grab().toImage()

    try:
        blank = []
        for sk in theme.STYLES:
            theme.configure(sk)
            for key in backdrops.ARTS:
                img = backdrops.render(key, 150, 120).scaled(30, 24)
                if len({img.pixel(x, y) for x in range(30) for y in range(24)}) < 3:
                    blank.append(f"{key}@{sk}")
        theme.configure("catchat")
        grouped = [a for arts in backdrops.STYLE_ARTS.values() for a in arts]
        check("30 pictures, each drawn in code - three for every style (the first is the style's own) - in every "
              "style (300 combinations), none of them empty",
              len(backdrops.ARTS) == 30 and sorted(grouped) == sorted(backdrops.ARTS)
              and set(backdrops.STYLE_ARTS) == set(theme.STYLES)
              and all(len(a) == 3 for a in backdrops.STYLE_ARTS.values()) and not blank, str(blank))
        items = pet._bg_items()
        keys = [it.key for it in items]
        groups = [it for it in items if it.key.startswith("chatbg_group:")]
        check("Settings -> Chat background: Style's own (names it), None, then a category per style - each with its "
              "3 pictures, with previews; 'Your own picture…' and Strength",
              keys[:2] == ["chatbg:style", "chatbg:none"] and [g.key for g in groups] == [
                  f"chatbg_group:{k}" for k in theme.STYLES] and all(
                  [c.key for c in g.children] == [f"chatbg:{a}" for a in backdrops.STYLE_ARTS[g.key.split(':')[1]]]
                  and all(c.picture is not None for c in g.children) for g in groups)
              and groups[0].label == "Cat Chat" and groups[0].note == "YOUR STYLE" and items[0].note == "PAW PRINTS"
              and "chatbg:add" in keys and keys[-1] == "chatbg_strength" and items[0].checked, str(keys))
        pet._on_menu("chatbg:aurora")
        mid = next(g for g in pet._bg_items() if g.key == "chatbg_group:midnight")
        check("a picture from another style's category: chosen, and its category names it",
              pet.saved.chat_bg == "aurora" and chat.backdrop.key == "aurora" and mid.note == "AURORA"
              and next(c for c in mid.children if c.key == "chatbg:aurora").checked, mid.note)
        pet._on_menu("chatbg:none")
        plain = corner(view_img())
        pet._on_menu("chatbg:ocean")
        sea = corner(view_img())
        field = QColor(theme.current().field).rgb()
        check("choosing one: saved, and the chat's message area shows it (None: the plain colour)",
              pet.saved.chat_bg == "ocean" and chat.backdrop.key == "ocean" and plain == {field}
              and len(sea) > 2 and sea != plain, f"{len(plain)} / {len(sea)} colours")
        chat.set_fullscreen(True)
        app.processEvents()
        big = corner(view_img())
        wide = chat.view.viewport().width()
        chat.set_fullscreen(False)
        app.processEvents()
        check("...in the big chat too (drawn for its size)", len(big) > 2 and wide > chat.view.viewport().width(),
              f"{wide}px wide")
        check("with a picture the text keeps its distance from the border (no plain strip around the picture)",
              "padding: 0px" in chat.view.styleSheet() and chat.view.document().documentMargin() > 4)
        chat._reset_view()
        chat._flush()
        margin_kept = chat.view.document().documentMargin() > 4
        pet._on_menu("chatbg:style")
        theme.configure("midnight")
        night = chat.backdrop.key
        theme.configure("catchat")
        check("'Style's own' follows the style (Midnight: the night sky, Cat Chat: paw prints); a new chat keeps "
              "the text's distance", night == "night" and chat.backdrop.key == "paws" and margin_kept, night)
        pet._on_menu("chatbg:strength:strong")
        check("Strength: soft / normal / strong - saved and shown", pet.saved.chat_bg_strength == "strong"
              and chat.backdrop.strength == "strong")
        pet._on_menu("chatbg:strength:normal")
        # the user's own picture
        src = test / "My Holiday Photo.png"
        pic = QImage(3000, 2000, QImage.Format.Format_RGB32)
        pic.fill(QColor(220, 30, 30))
        pic.save(str(src))
        n = len(chat.msgs)
        pet._add_own_bg(str(src))
        kept = list((test / "backgrounds").iterdir())
        copy = QImage(str(kept[0])) if kept else QImage()
        img = view_img()
        px = QColor(img.pixel(2, img.height() // 2))
        said = " ".join(m.text for m in chat.msgs[n:])
        chosen = bool(kept) and pet.saved.chat_bg == f"own:{kept[0].name}"
        check("your own picture: a copy is kept and shown behind a veil of the chat's colour - the chat says so",
              chosen and px.red() > px.green() + 20 and "My Holiday Photo.png" in said,
              f"{[k.name for k in kept]} {px.name()} {said[:60]}")
        check("...the copy is at most 2560 pixels and the original stays where it was",
              max(copy.width(), copy.height()) == backdrops.MAX_SIDE and src.is_file(),
              f"{copy.width()}x{copy.height()}")
        own_group = next((it for it in pet._bg_items() if it.key == "chatbg_group:own"), None)
        own_items = own_group.children if own_group is not None else []
        check("...it's in the 'Your pictures' category with its preview, chosen - and 'Remove this picture' shows",
              len(own_items) == 2 and own_items[0].checked and own_items[0].picture is not None
              and own_items[0].label == "My Holiday Photo" and own_items[1].key == "chatbg:remove",
              str([it.label for it in own_items]))
        bad = test / "notes.png"
        bad.write_text("not a picture", encoding="utf-8")
        n = len(chat.msgs)
        pet._add_own_bg(str(bad))
        check("something that isn't a picture is refused with a reason - the background stays",
              pet.saved.chat_bg.startswith("own:") and any("isn't a picture" in m.text for m in chat.msgs[n:]))
        st = persistence.SavedState(chat_bg=pet.saved.chat_bg)
        check("the choice is saved - but not in an exported progress file", "chat_bg" not in
              persistence.progress_of(st) and persistence._from_dict({"chat_bg": 5}).chat_bg == "style")
        pet._on_menu("chatbg:remove")
        check("Remove this picture: its copy is deleted, back to the style's own",
              pet.saved.chat_bg == "style" and not list((test / "backgrounds").iterdir())
              and chat.backdrop.key == "paws")
        check("a picture that's gone (deleted by hand) falls back to the style's own",
              backdrops.normalize("own:gone-123456.jpg") == "style")
    finally:
        backdrops.own_dir = real_dir                                    # type: ignore[assignment]
        pet.saved.chat_bg, pet.saved.chat_bg_strength = before[0], before[1]
        theme.configure(before[2])
        chat.set_backdrop(pet.saved.chat_bg, pet.saved.chat_bg_strength)
        chat.hide()
        chat.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, False)


def main() -> int:
    setup_logging(False)
    win32.set_dpi_awareness()
    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    from pixelcat import settings
    from pixelcat.app import PixelCatApp
    from pixelcat.persistence import SavedState
    from pixelcat.settings import load_config

    written: list[tuple[str, object]] = []
    settings.save_user_setting = lambda k, v: written.append((k, v))   # never touch the real config
    pet = PixelCatApp(app, load_config(), SavedState(autostart_asked=True), selftest=1)
    pet.save = lambda: None
    m = pet.menu
    out = ROOT / "build" / "preview"
    out.mkdir(parents=True, exist_ok=True)

    def render(name: str) -> None:
        m.u = 3
        w, h = m._layout()
        m.resize(w, h)
        m.grab().save(str(out / name))

    def row(key: str) -> int:
        return next(i for i, (it, _d, _r) in enumerate(m._rows) if it.key == key)

    m.items = pet._menu_items()
    m.expanded.clear()
    top = [it.key for it in m.items]
    check("on top: Pause, Chat, Minigames, Cosmetics, Settings, Quit",
          top == ["pause", "chat", "games", "cosmetics", "settings", "quit"], str(top))
    games = next(it for it in m.items if it.key == "games").children
    sets = next(it for it in m.items if it.key == "settings").children
    check("Minigames: all 8 games (and Feed)", [c.key for c in games] == [
        "game:ball", "game:laser", "game:treats", "game:knock", "game:mice", "game:fishing", "game:hide",
        "game:boxes", "feed"] and games[0].label == "Play ball", str([c.label for c in games]))
    check("at the start only Play ball, Laser pointer and Treat toss are unlocked; the rest shows its stage",
          [c.locked for c in games[:8]] == [False, False, False, True, True, True, True, True]
          and games[3].note.startswith("STAGE "), str([(c.label, c.note) for c in games]))
    cos = next(it for it in m.items if it.key == "cosmetics").children
    check("Cosmetics: Cat Pass (stage + progress bar), Skins, Hats", [c.key for c in cos] == ["pass", "skins", "hats"]
          and cos[0].bar is not None and cos[0].note == "STAGE 1", str([(c.label, c.note) for c in cos]))
    hat_rows = [h for g in cos[2].children[1:] for h in g.children]
    check("11 skins (only Charcoal unlocked at first); No hat + 115 hats in 10 groups (all locked at first)",
          len(cos[1].children) == 11 and [c.key for c in cos[1].children if not c.locked] == ["skin:charcoal"]
          and cos[2].children[0].key == "hat:" and len(cos[2].children) == 11 and len(hat_rows) == 115
          and not any(not h.locked for h in hat_rows) and cos[2].children[1].note == "0/10",
          f"{len(cos[2].children) - 1} groups, {len(hat_rows)} hats, {cos[2].children[1].note}")
    check("Settings: Name, Style, Accent color, Size, Font, Chat background, AI model, Cat's VM, Phone, Your "
          "progress, then the on/off settings",
          [c.key for c in sets] == ["set_name", "set_style", "set_accent", "set_size", "set_font", "set_bg",
                                    "set_model", "set_vm", "set_phone", "progress", "quiet", "autostart", "automode",
                                    "bgmode", "preload_ai", "explore"],
          str([c.label for c in sets]))
    styles = sets[1].children
    check("10 styles to choose from, the current one marked", len(styles) == 10
          and sum(1 for c in styles if c.checked) == 1 and styles[0].label == "Cat Chat", str([c.label for c in styles]))
    local = [c for c in sets[6].children if c.key != "ext"]
    check("AI models from tiny to huge, with sizes and which are downloaded - then External AI models",
          [c.label for c in local][0] == "Tiny 0.8B" and [c.label for c in local][-1] == "Huge 122B"
          and any("READY" in c.note for c in local) and sets[6].children[-1].label == "External AI models",
          str([c.note for c in local]))
    render("menu_closed.png")
    check("the sections start folded: 6 rows", len(m._rows) == 6)
    m._activate(row("games"))
    check("clicking a section folds it open", len(m._rows) == 6 + len(games)
          and [d for _it, d, _r in m._rows].count(1) == len(games))
    m._activate(row("settings"))
    check("one section open at a time: opening Settings folds Minigames", len(m._rows) == 6 + len(sets)
          and "games" not in m.expanded and "settings" in m.expanded)
    m._activate(row("set_style"))
    check("sections fold open inside sections (Settings -> Style)", any(it.key == "style:midnight" for it, _d, _r
                                                                         in m._rows))
    render("menu_open.png")
    # a setting: toggles, menu stays open, new state shown
    closed: list[bool] = []
    real_close = m.close
    m.close = lambda: (closed.append(True), real_close())[1]  # type: ignore[method-assign]
    m.isVisible = lambda: True  # type: ignore[method-assign]   (as if it were open on screen)
    was = pet.saved.auto_mode
    m._activate(row("automode"))
    now = next(c for it in m.items for c in it.children if c.key == "automode")
    check("clicking a setting toggles it and keeps the menu open, showing the new state",
          pet.saved.auto_mode != was and not closed and now.checked == pet.saved.auto_mode)
    m._activate(row("automode"))
    background_checks(pet, m, row)
    foreground_ask_checks(pet)
    pre = pet.cfg.preload_on_start
    m._activate(row("preload_ai"))
    check("'Load AI at start' is a setting too (saved in your own config.json)",
          pet.cfg.preload_on_start != pre and written[-1] == ("preload_on_start", not pre))
    m._activate(row("preload_ai"))
    check("the section stays open after a toggle", "settings" in m.expanded)
    # a style: applies at once, menu stays open
    from pixelcat.ui import theme

    looks: list[tuple] = []
    real_set = pet._set_look
    pet._set_look = lambda k, v: (looks.append((k, v)), theme.configure(**{k: v}))  # type: ignore[method-assign]
    m._activate(row("style:midnight"))
    check("clicking a style applies it at once and the menu stays open (style saved)",
          looks == [("style", "midnight")] and theme.current().key == "midnight" and not closed)
    m._activate(row("style:catchat"))
    pet._set_look = real_set  # type: ignore[method-assign]
    # a model that isn't downloaded: asks first
    asked: list[str] = []
    pet.open_chat = pet._ensure_chat  # type: ignore[method-assign]   (not shown on screen)
    pet._ensure_chat()
    pet.chat.ask_confirm = lambda text, cb, allow_always=False: asked.append(text)  # type: ignore[method-assign]
    before = pet.cfg.model
    m._activate(row("set_model"))
    m._activate(row("model:qwen3.5:122b-a10b"))
    check("picking a model that isn't downloaded asks before downloading it (81 GB)",
          asked and "81 GB" in asked[0] and pet.cfg.model == before, asked[0] if asked else "")
    # locked things do nothing
    from pixelcat import progress

    m.expanded = {"games"}
    m.items = pet._menu_items()
    m._layout()
    began: list[str] = []
    real_begin = pet._begin_game
    pet._begin_game = lambda k: began.append(k)  # type: ignore[method-assign]
    m._activate(row("game:hide"))
    check("clicking a locked game does nothing (menu stays open)", not began and not closed)
    # the first time: an explanation first (a fake popup - nothing on screen)
    from PySide6.QtCore import QObject, Signal

    class FakePop(QObject):
        answered = Signal(bool)

        def close_later(self, _s: float) -> None: ...

    pops: list[tuple] = []

    def fake_popup(title, text, ok, cancel=None, picture=None):  # type: ignore[no-untyped-def]
        fp = FakePop()
        pops.append((title, text, ok, cancel, picture, fp))
        return fp

    pet._popup = fake_popup  # type: ignore[method-assign]
    pet.selftest = 0
    m._activate(row("game:laser"))
    check("the first time a game is played, a little window explains it first", bool(pops) and not began
          and pops[0][0] == "Laser pointer" and "laser" in pops[0][1] and pops[0][2] == "LET'S PLAY!"
          and pops[0][4] is not None, str(pops[0][:4]) if pops else "")
    pops[0][5].answered.emit(True)
    check("'Let's play!' starts the game and it is not explained again", began == ["laser"]
          and "laser" in pet.saved.tutorials_seen)
    pet.start_minigame("laser")
    check("the second time it starts right away", began == ["laser", "laser"] and len(pops) == 1)
    pet.start_minigame("treats")
    pops[-1][5].answered.emit(False)
    check("'Not now' doesn't start it (and it is explained again next time)", began[-1] == "laser"
          and "treats" not in pet.saved.tutorials_seen)
    pet._begin_game = real_begin  # type: ignore[method-assign]
    # XP: stages unlock things, with a result window
    pet.saved.xp = progress.xp_to_reach(4) - 10
    pops.clear()
    pet._award("laser", "Laser pointer", 40, "12 pounces!", "")
    check("XP from a game fills the Cat Pass; a new stage unlocks something (shown in the result window)",
          progress.state(pet.saved.xp).stage == 4 and pops and "+40 XP" in pops[-1][1] and "Ginger" in pops[-1][1]
          and pops[-1][2] == "PUT IT ON", pops[-1][1] if pops else "")
    pops[-1][5].answered.emit(True)
    check("'Put it on' wears the new skin at once", pet.saved.skin == "ginger" and pet.sprites.skin.key == "ginger")
    pet.selftest = 1
    # cosmetics: pick a skin and a hat, menu stays open
    from pixelcat.sprites import hats as hat_art

    pet.saved.xp = progress.xp_to_reach(12)
    first = next(k for kind, k in progress.REWARDS if kind == "hat")
    m.expanded = {"cosmetics", "hats", f"hatgroup:{hat_art.HATS[first].group}"}
    m.items = pet._menu_items()
    m._layout()
    closed.clear()
    m._activate(row(f"hat:{first}"))
    check(f"Cosmetics -> Hats -> a group: a hat ({first}) goes on at once and the menu stays open",
          pet.saved.hat == first and pet.overlay.hat == first and not closed)
    group_row = next(it for it, _d, _r in m._rows if it.key == f"hatgroup:{hat_art.HATS[first].group}")
    check("the group shows how many of its hats you have (and that you wear one of them)",
          group_row.note.endswith("WEARING") and group_row.note.split("/")[0] != "0", group_row.note)
    m._activate(row("hat:"))
    check("'No hat' takes it off", pet.saved.hat == "" and pet.overlay.hat == "")
    locked = next(it.key for it, _d, _r in m._rows if it.key.startswith("hat:") and it.locked)
    m._activate(row(locked))
    check(f"a locked hat ({locked[4:]}) can't be worn", pet.saved.hat == "")
    m.expanded = {"cosmetics", "skins"}
    m.items = pet._menu_items()
    m._layout()
    m._activate(row("skin:snow"))
    check("Cosmetics -> Skins: the cat changes skin at once", pet.sprites.skin.key == "snow" and not closed)
    m._activate(row("skin:galaxy"))
    check("a locked skin can't be picked", pet.sprites.skin.key == "snow")
    m.expanded = {"cosmetics", "pass"}
    m.items = pet._menu_items()
    m._layout()
    stages = [it for it, _d, _r in m._rows if it.key.startswith("pass:")]
    check("the Cat Pass lists the stages around you: what each unlocks, how much XP is still needed",
          len(stages) == 8 and any(not it.locked for it in stages) and any(it.locked and it.note.endswith("XP")
                                                                           for it in stages),
          str([(it.label, it.note) for it in stages]))
    render("menu_cosmetics.png")
    m.expanded = {"cosmetics", "hats", "hatgroup:magic"}
    m.items = pet._menu_items()
    render("menu_hats.png")
    # a menu taller than the screen scrolls
    from PySide6.QtCore import QPoint, QPointF
    from PySide6.QtGui import QWheelEvent

    m.u = 3
    m._work = (0, 0, 1200, 700)
    m.expanded = {"cosmetics", "hats", "hatgroup:magic"}
    m.items = pet._menu_items()
    m._reposition()
    tall = m._content_h
    check("a menu taller than the screen fits on it and scrolls", m.height() <= 700 and m._scroll_max > 0
          and tall > 700, f"content {tall}px, window {m.height()}px")
    y = m._view_top() + 5
    before = m._row_at(QPoint(40, y))
    m.wheelEvent(QWheelEvent(QPointF(40, y), QPointF(40, y), QPoint(0, 0), QPoint(0, -240), Qt.MouseButton.NoButton,
                             Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False))
    after = m._row_at(QPoint(40, y))
    check("the mouse wheel scrolls the rows (the header stays)", m._scroll > 0 and after > before,
          f"scroll {m._scroll}, row {before} -> {after}")
    m._hover = 0
    for _ in range(len(m._rows) - 1):
        m.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier))
    r = m._rows[m._hover][2]
    check("arrow keys scroll to the highlighted row", m._view_top() <= r.top() - m._scroll
          and r.bottom() - m._scroll <= m._view_bottom(), f"row {m._hover}, scroll {m._scroll}")
    m._scroll = 0
    m._work = (0, 0, 1920, 1080)
    pet._set_skin("charcoal")
    pet.saved.xp = 0
    # a game: menu closes, the game starts
    pet._refresh_windows()                       # the cat needs its world (monitors, windows) to play
    pet.brain.place(pet.brain.smap.floors[0].x1 + 400, pet.brain.smap.floors[0].y - 1)
    m.expanded = {"games"}
    m.items = pet._menu_items()
    m._layout()
    closed.clear()
    m._activate(row("game:ball"))
    check("clicking Play ball closes the menu and starts the game", bool(closed) and pet.game.active)
    m.items = pet._menu_items()
    m._layout()
    label = next(c.label for it in m.items for c in it.children if c.key == "stopgame")
    check("during a game it says 'Stop playing ball'", label == "Stop playing ball", label)
    pet.game.stop(poof=False)
    # keyboard: arrows move, Enter folds a section
    m.expanded.clear()
    m.items = pet._menu_items()
    m._layout()
    m._hover = -1
    for _ in range(3):
        m.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier))
    m.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier))
    check("keyboard: arrow keys and Enter open Minigames", "games" in m.expanded)
    m._hover = -1
    m.expanded = {"cosmetics", "pass"}
    m.items = pet._menu_items()
    m._layout()
    seen = set()
    for _ in range(len(m._rows) + 2):
        m.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier))
        seen.add(m._rows[m._hover][0].key)
    check("keyboard skips the Cat Pass info rows", not any(k.startswith("pass:") or k == "pass_total" for k in seen),
          str(sorted(seen)))
    # dragging the menu by its title moves it; it stays there when sections fold open
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QMouseEvent

    m.expanded = set()
    m.items = pet._menu_items()
    m._work = (0, 0, 1920, 1080)
    m._avoid = (900, 500, 996, 596)
    m._user_pos = None
    m._reposition()
    start = m.pos()
    grab_at = QPointF(30, 8)

    def mev(kind, local):  # type: ignore[no-untyped-def]
        glob = QPointF(m.pos().x() + local.x(), m.pos().y() + local.y())
        btn = Qt.MouseButton.LeftButton
        return QMouseEvent(kind, local, glob, btn, btn if kind != QEvent.Type.MouseButtonRelease else
                           Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)

    fired: list[str] = []
    m.triggered.connect(fired.append)
    m.mousePressEvent(mev(QEvent.Type.MouseButtonPress, grab_at))
    for i in range(1, 11):
        m.mouseMoveEvent(mev(QEvent.Type.MouseMove, QPointF(grab_at.x() - 40 + (m.pos().x() - start.x()) * 0 - 0,
                                                            grab_at.y() + 0)) if False else
                         QMouseEvent(QEvent.Type.MouseMove, grab_at,
                                     QPointF(start.x() + grab_at.x() - 40 * i, start.y() + grab_at.y() - 25 * i),
                                     Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                                     Qt.KeyboardModifier.NoModifier))
    m.mouseReleaseEvent(mev(QEvent.Type.MouseButtonRelease, grab_at))
    moved = m.pos()
    check("the menu can be dragged by its title (and letting go isn't a click)",
          (moved.x(), moved.y()) == (start.x() - 400, start.y() - 250) and not fired,
          f"{(start.x(), start.y())} -> {(moved.x(), moved.y())}")
    m._activate(row("games"))
    check("...and stays where you put it when a section folds open", (m.pos().x(), m.pos().y()) ==
          (moved.x(), moved.y()), f"{(m.pos().x(), m.pos().y())}")
    from pixelcat.desktop import system

    check("'Start with Windows' shows the real setting (not changed by this test)",
          next(c for c in sets if c.key == "autostart").checked is system.autostart_enabled())
    name_and_chat_checks(pet, m, row)
    history_and_effort_checks(pet)
    composer_checks(pet)
    fullscreen_checks(pet)
    side_panel_checks(pet)
    todo_checks(pet)
    backdrop_checks(pet)
    vm_kind_checks(pet, written)
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed", flush=True)
    return 0 if not failed else 1


def vm_kind_checks(pet, written: list) -> None:  # type: ignore[no-untyped-def]
    """Settings -> Cat's VM: VirtualBox only (never the real VirtualBox here)."""
    from pixelcat.vm.vbox import VBoxAvailability

    pet.vm._avail = (time.monotonic(), VBoxAvailability(installed=False))
    vb_missing = [c.key for c in pet._vm_items()]
    pet.vm._avail = (time.monotonic(), VBoxAvailability(installed=True, version="7.2.22"))
    vb_ready = [c.key for c in pet._vm_items()]
    pet.vm._avail = None
    check("Cat's VM: VirtualBox only (no kind to pick, no Windows Sandbox); VirtualBox missing -> Install "
          "VirtualBox, installed -> Set up my VM", not any(k in vb_missing for k in ("vm:kind", "vm:enable",
                                                                                       "vm:graphics"))
          and "vm:vbox_install" in vb_missing and "vm:vbox_setup" in vb_ready and "vm:vbox_install" not in vb_ready,
          f"{vb_missing} | {vb_ready}")


if __name__ == "__main__":
    rc = main()
    os._exit(rc)
