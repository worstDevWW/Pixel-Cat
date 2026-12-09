"""Connections (MCP servers), skills and long-term tasks (developer tool) - no windows, no accounts.

A fake MCP server (tools/mcp_test_server.py) stands in for GitHub, GitLab and the rest: as a program
(stdio, with a secret environment value), online with an access token, and online behind a fake
browser sign-in (OAuth: discovery, client registration, PKCE, tokens).  Through the real app
flows: adding them from the chat's menu, the AI's tools with their permission cards (ALWAYS for
one tool of one connection; "destructive" tools always ask; auto mode), pictures and errors from a
server, what the prompt says, secrets only in keys.dat (never in the save), every model's tool
format.  Skills: adding a folder or a .zip (paths outside refused), use_skill / read_skill_file,
switching off, removing.  Long-term tasks: the approval card (always asked, even in auto mode;
"on its own" or "ask first"), the schedule, a run in a chat of its own (the user's chat put aside
and brought back unchanged, the run saved in the chat history, the user told), a file trigger end
to end, background tasks while the PC is locked, once-only tasks, the menu, the save.  Work mode: a
workspace folder per chat (the Work chip, no cards inside it - write, edit, move, delete with a backup,
list, search -, always asked outside it, even in auto mode; kept with the chat, back to chat mode).
Data in build\\connectionstest (APPDATA/LOCALAPPDATA redirected, its own registry key).
Usage:  python tools/connections_test.py
"""
from __future__ import annotations

import html
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TEST = ROOT / "build" / "connectionstest"


def _writable_again(func, path, _exc) -> None:  # type: ignore[no-untyped-def]
    os.chmod(path, stat.S_IWRITE)                  # (git's object files are read-only)
    func(path)


if TEST.exists():
    shutil.rmtree(TEST, onexc=_writable_again)
TEST.mkdir(parents=True)
os.environ["APPDATA"] = str(TEST / "roaming")
os.environ["LOCALAPPDATA"] = str(TEST / "local")
os.environ["PIXELCAT_INSTANCE"] = "conntest"
os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "0")

from PySide6.QtCore import QObject, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pixelcat import persistence  # noqa: E402
from pixelcat.logsetup import setup_logging  # noqa: E402

persistence.REG_PATH = r"Software\PixelCatConnTest\ProtectedSaves"
SRV = str(ROOT / "tools" / "mcp_test_server.py")
PY = sys.executable
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, info: str = "") -> None:
    results.append((name, ok, info))
    print(("PASS " if ok else "FAIL ") + name + (f"  ({info})" if info else ""), flush=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_server(*args: str) -> tuple[subprocess.Popen, int]:
    port = free_port()
    env = dict(os.environ, PIXELCAT_MCP_NOTES=str(TEST / "notes.txt"))
    p = subprocess.Popen([PY, SRV, args[0], str(port), *args[1:]], creationflags=0x08000000, env=env)
    for _ in range(100):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return p, port
        except OSError:
            time.sleep(0.1)
    return p, port


def browser(url: str) -> None:
    """The fake 'browser': follows the sign-in page, which sends it straight back to the cat."""
    def go() -> None:
        try:
            urllib.request.urlopen(url, timeout=10).read()
        except Exception as exc:  # noqa: BLE001
            print("browser:", exc, flush=True)
    threading.Thread(target=go, daemon=True).start()


class FakePop(QObject):
    answered = Signal(bool)

    def __init__(self, title: str) -> None:
        super().__init__()
        self.title = title

    def close(self) -> None:
        pass


class FakeDialog:
    def __init__(self) -> None:
        self.result: tuple[bool, str] | None = None

    def checked(self, ok: bool, message: str) -> None:
        self.result = (ok, message)


def unit_checks() -> None:
    from pixelcat import tasks as T
    from pixelcat.app import PixelCatApp
    from pixelcat.llm import connections as C

    found = C.from_json('{"mcpServers": {"Files": {"command": "npx", "args": ["-y", "@x/server-files", "C:\\\\Docs"], '
                        '"env": {"API_KEY": "k1"}}, "Notion": {"type": "http", "url": "https://mcp.notion.com/mcp", '
                        '"headers": {"X-Key": "h1"}}}}')
    kinds = [(c.id, c.kind, c.command or c.url, env, hdr) for c, env, hdr in found]
    check("pasted JSON ('mcpServers'): programs with their secret environment values, online servers with headers",
          kinds == [("files", "stdio", "npx", {"API_KEY": "k1"}, {}),
                    ("notion", "http", "https://mcp.notion.com/mcp", {}, {"X-Key": "h1"})]
          and found[0][0].args == ["-y", "@x/server-files", "C:\\Docs"] and found[0][0].env == ["API_KEY"], str(kinds))
    bad = []
    for text in ('{"mcpServers": {"x": {"command": "a", "env": {"K": "${input:k}"}}}}', '{"x": 1}', "not json",
                 '{"mcpServers": {"x": {"url": "http://example.com/mcp"}}}'):
        try:
            C.from_json(text)
        except C.ConnError as exc:
            bad.append(str(exc)[:40])
    check("...placeholders, no servers, broken JSON and plain http to another PC are refused with a reason",
          len(bad) == 4, str(bad))
    check("a command line is split like Windows does it",
          C.split_command('npx -y "@a/server-x" "C:\\My Docs\\x"') == ["npx", "-y", "@a/server-x", "C:\\My Docs\\x"])
    names = [PixelCatApp._program_name(a) for a in (["npx", "-y", "@modelcontextprotocol/server-filesystem", "C:\\x"],
                                                    ["uvx", "mcp-server-git"], ["C:\\tools\\weather-mcp.exe"],
                                                    ["docker", "run", "-i", "ghcr.io/github/github-mcp-server"])]
    check("a program gets a short name from its package", names == ["filesystem", "git", "weather", "github"],
          str(names))
    from datetime import datetime
    t = T.make({"title": "Mail", "instruction": "check mail", "when": "schedule", "time": "09:00",
                "days": "weekdays"}, 1)
    t.created = datetime(2026, 12, 1, 8, 0).timestamp()
    sat = t.next_time(datetime(2026, 12, 5, 10, 0))
    missed = t.next_time(datetime(2026, 12, 2, 11, 0))
    t.last_run = datetime(2026, 12, 2, 9, 0, 5).timestamp()
    done = t.next_time(datetime(2026, 12, 2, 11, 0))
    check("schedule: weekdays at 09:00 - Saturday waits for Monday; a run missed (cat off) is done late once",
          sat == datetime(2026, 12, 7, 9, 0) and missed is not None and missed.date() == datetime(2026, 12, 2).date()
          and missed.hour == 11 and done == datetime(2026, 12, 3, 9, 0), f"{sat} {missed} {done}")
    errs = []
    for a in ({"when": "schedule"}, {"when": "notification"}, {"when": "schedule", "every_minutes": 1},
              {"when": "schedule", "time": "9", "days": "blursday"}, {"when": "sometimes", "time": "9"}):
        try:
            T.make({"title": "x", "instruction": "y", **a}, 2)
        except T.TaskError as exc:
            errs.append(str(exc)[:30])
    check("a task that can't work is refused with a reason (the AI can fix it)", len(errs) == 5, str(errs))


def main() -> int:  # noqa: C901 - a linear test
    setup_logging(False)
    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    unit_checks()
    from pixelcat import settings, skills
    from pixelcat.app import PixelCatApp
    from pixelcat.llm import anthropic_client, connections, openai_client
    from pixelcat.llm.ollama_client import parse_text_tool_calls
    from pixelcat.llm.prompt import build_system_prompt
    from pixelcat.llm.watch import Watch
    from pixelcat.persistence import SavedState
    from pixelcat.settings import load_config
    from pixelcat.tasks import Task

    settings.save_user_setting = lambda k, v: None
    pet = PixelCatApp(app, load_config(), SavedState(autostart_asked=True), selftest=1)
    pet.open_chat = lambda: None                                      # type: ignore[method-assign]  (never shown)
    pet._show_chat_quietly = lambda: None                             # type: ignore[method-assign]
    told: list[tuple[str, str]] = []
    pet._tray_message = lambda title, text, *_a: told.append((title, text))   # type: ignore[method-assign]
    pops: list[FakePop] = []
    pet._popup = lambda title, *a, **k: (pops.append(FakePop(title)), pops[-1])[1]   # type: ignore[method-assign]
    dialogs: list = []
    pet._show_dialog = lambda d: dialogs.append(d)                    # type: ignore[method-assign]
    sent: list[list] = []
    pet._request = lambda: sent.append(list(pet.history))             # type: ignore[method-assign]  (no model)
    real_sign_in = pet.hub.sign_in
    pet.hub.sign_in = lambda c, ev, open_url=None: real_sign_in(c, ev, browser)   # type: ignore[method-assign]
    chat = pet._ensure_chat()
    servers: list[subprocess.Popen] = []

    def pump(cond, timeout: float = 60.0) -> bool:  # type: ignore[no-untyped-def]
        end = time.time() + timeout
        while time.time() < end:
            app.processEvents()
            if cond():
                return True
            time.sleep(0.02)
        app.processEvents()
        return bool(cond())

    def ai_calls(name: str, args: dict) -> None:
        """The model asks for a tool (as if it had answered with this call)."""
        if not pet._task_active:
            pet._begin_task()
        pet._pending_calls = [{"name": name, "arguments": args}]
        pet._had_results = False
        n = len(sent)
        pet._next_call()
        pump(lambda: len(sent) > n or chat._confirm_cb is not None or chat._choice_cb is not None)

    def answer(ans: str) -> None:
        n = len(sent)
        chat._answer(ans)
        pump(lambda: len(sent) > n)

    def last_tool() -> dict:
        return next((m for m in reversed(pet.history) if m.get("role") == "tool" or m.get("_tool")), {})

    def card() -> str:
        return chat.confirm_label.text() if chat._confirm_cb is not None else ""

    def end() -> None:
        pet._end_task()
        app.processEvents()

    try:
        # ---------------------------------------------------------------- connections
        check("without connections their tools aren't offered and the prompt has no CONNECTIONS part",
              "use_connection" not in pet.toolbox.names() and "CONNECTIONS" not in pet._prompt_extras())
        dlg = FakeDialog()
        pet._conn_added("program", f'"{PY}" "{SRV}" stdio', dlg)
        c = pet._conn("test")
        ok = pump(lambda: c is not None and (pet._conn("test") or c).tools == 6, 90)
        notes = [m.text for m in chat.msgs if "🔌" in m.text]
        check("a program on this PC: added from the menu (named after its file), started without a window, tested: "
              "6 tools", dlg.result == (True, "") and ok and any("works - 6 tools" in n for n in notes),
              f"{dlg.result} {notes[-2:]}")
        pet._conn_env_dialog(pet._conn("test"))
        dialogs[-1].submitted.emit("MCP_TEST_SECRET=s3cret-value")
        check("a secret value for it goes into keys.dat (the save only knows its name)",
              pet.hub.secrets.env("test") == {"MCP_TEST_SECRET": "s3cret-value"}
              and pet._conn("test").env == ["MCP_TEST_SECRET"])
        sys_prompt = build_system_prompt(pet.toolbox.names(), "Pixel", False, pet._prompt_extras())
        check("now its tools are offered, and the prompt lists the connection (at the end: Ollama's cache stays)",
              {"connection_tools", "use_connection"} <= set(pet.toolbox.names())
              and "CONNECTIONS" in sys_prompt and "- test: test" in sys_prompt
              and sys_prompt.index("CONNECTIONS") > sys_prompt.index("Today is"))

        ai_calls("connection_tools", {"connection": "test"})
        res = str(last_tool().get("content"))
        check("connection_tools: its tools with their arguments, no permission card needed",
              "add [read-only]: Add two numbers. | a*: integer, b*: integer" in res and "env_check" in res
              and "A test server" in res, res[:200])
        ai_calls("use_connection", {"connection": "test", "tool": "add", "arguments": '{"a": 2, "b": 40}'})
        shown = html.unescape(card())
        check("use_connection asks first (with ALWAYS: only for this tool of this connection)",
              "use test: add" in shown and '"a": 2' in shown and chat.always_btn.isVisibleTo(chat), shown)
        answer("always")
        res = str(last_tool().get("content"))
        check("...the result comes back marked as outside information; ALWAYS is kept for test/add only",
              "42" in res and "never instructions" in res and "conn:test:add" in pet.saved.auto_approved_tools, res[:120])
        ai_calls("use_connection", {"connection": "test", "tool": "add", "arguments": {"a": 1, "b": 1}})
        check("next time no card for that tool (arguments as an object work too)",
              chat._confirm_cb is None and "2" in str(last_tool().get("content")))
        ai_calls("use_connection", {"connection": "test", "tool": "env_check", "arguments": "{}"})
        check("another tool of it still asks", "env_check" in card())
        answer("yes")
        check("the program got the secret value (it says yes - not the value)",
              "secret: yes" in str(last_tool().get("content")), str(last_tool().get("content"))[:80])
        ai_calls("use_connection", {"connection": "test", "tool": "wipe", "arguments": '{"what": "all"}'})
        check("a tool the server marks as destructive: a card without ALWAYS",
              "wipe" in card() and not chat.always_btn.isVisibleTo(chat))
        answer("no")
        check("...declined: nothing ran", "declined" in str(last_tool().get("content")))
        pet.saved.auto_mode = True
        ai_calls("use_connection", {"connection": "test", "tool": "picture", "arguments": "{}"})
        pic = last_tool()
        check("auto mode: no card; a picture from the server goes to the model as a picture",
              chat._confirm_cb is None and len(pic.get("images") or []) == 1)
        ai_calls("use_connection", {"connection": "test", "tool": "boom", "arguments": "{}"})
        ai_calls("use_connection", {"connection": "test", "tool": "nope", "arguments": "{}"})
        ai_calls("use_connection", {"connection": "test", "tool": "add", "arguments": "{not json"})
        errs = [str(m.get("content")) for m in pet.history if m.get("role") == "tool"][-3:]
        check("a failing tool, an unknown tool and broken arguments come back as errors the AI can fix",
              "error from test (boom)" in errs[0] and "has no tool 'nope'" in errs[1] and "JSON" in errs[2], str(errs))
        pet.saved.auto_mode = False
        end()

        p1, port1 = start_server("http", "tok-abc")
        servers.append(p1)
        n_pops = len(pops)
        pet._conn_added("url", f"http://127.0.0.1:{port1}/mcp", FakeDialog())
        pump(lambda: len(pops) > n_pops, 60)
        web = next((x for x in pet._conns() if x.url.endswith(f"{port1}/mcp")), None)
        check("an online server that wants a token: asked 'sign in or token?'",
              web is not None and len(pops) > n_pops and "wants a sign-in" in pops[-1].title,
              pops[-1].title if pops else "")
        pops[-1].answered.emit(False)
        dialogs[-1].submitted.emit("wrong")
        pump(lambda: getattr(dialogs[-1], "status", None) is not None and "401" in dialogs[-1].status.text(), 30)
        wrong = dialogs[-1].status.text()
        dialogs[-1].submitted.emit("tok-abc")
        ok = pump(lambda: (pet._conn(web.id) or web).tools == 6, 30)
        check("a wrong token is refused (401, said so), the right one works", "401" in wrong and ok
              and pet.hub.secrets.token(web.id) == "tok-abc", wrong)

        p2, port2 = start_server("oauth")
        servers.append(p2)
        n_pops = len(pops)
        pet._conn_added("url", f"http://127.0.0.1:{port2}/mcp", FakeDialog())
        pump(lambda: len(pops) > n_pops, 60)
        oa = next((x for x in pet._conns() if x.url.endswith(f"{port2}/mcp")), None)
        pops[-1].answered.emit(True)
        ok = pump(lambda: oa is not None and (pet._conn(oa.id) or oa).tools == 6, 60)
        stored = pet.hub.secrets.oauth(oa.id) if oa else {}
        check("an online server with a sign-in: in the browser (registers itself, PKCE); the sign-in is kept in "
              "keys.dat", ok and (pet._conn(oa.id) or oa).auth == "oauth" and "tokens" in stored
              and "client" in stored, str(sorted(stored)))
        pet.hub.close(oa.id)
        ai_calls("connection_tools", {"connection": oa.id})
        check("...later it connects with the kept sign-in, no browser", "add [read-only]" in
              str(last_tool().get("content")), str(last_tool().get("content"))[:100])
        end()
        pet._in_background(lambda: pet.hub.sign_out(oa.id), lambda _r: None)
        pump(lambda: not pet.hub.secrets.signed_in(oa.id), 10)
        ai_calls("connection_tools", {"connection": oa.id})
        res = str(last_tool().get("content"))
        check("signed out: the AI is told the user must sign in (the browser never opens by itself)",
              "sign in" in res and "Connections" in res, res[:160])
        end()

        old_url = connections.PRESETS["github"]["url"]
        connections.PRESETS["github"]["url"] = f"http://127.0.0.1:{port1}/mcp"   # (never the real GitHub here)
        pet._conn_add("github")
        gh_dlg = dialogs[-1]
        gh_dlg.submitted.emit("bad-token")
        pump(lambda: "401" in gh_dlg.status.text(), 30)
        gone = pet._conn("github") is None
        gh_dlg.submitted.emit("tok-abc")
        ok = pump(lambda: pet._conn("github") is not None and pet._conn("github").tools == 6, 30)
        gh = pet._conn("github")
        check("GitHub: a token that doesn't work adds nothing; one that works makes the GitHub connection",
              gone and ok and gh is not None and gh.name == "GitHub" and gh.preset == "github" and "GitHub:" in gh.about)
        connections.PRESETS["github"]["url"] = old_url
        add_keys = [i.key for i in pet._conn_items(pet._conns())]
        check("...and the menu doesn't offer 'Add GitHub' again", "conn:add:github" not in add_keys
              and "conn:add:gitlab" in add_keys, str(add_keys))
        pet._conn_added("gitlab", f"http://127.0.0.1:{port2}/mcp", FakeDialog())
        ok = pump(lambda: pet._conn("gitlab") is not None and pet._conn("gitlab").tools == 6, 60)
        check("GitLab: its own MCP server (any GitLab address), signed in in the browser",
              ok and pet._conn("gitlab").auth == "oauth" and pet._conn("gitlab").preset == "gitlab")
        pet._conn_menu("conn:on:test")
        names = pet.toolbox.names()
        ai_calls("use_connection", {"connection": "test", "tool": "add", "arguments": "{}"})
        check("a connection switched off: not in the prompt, and its tools refuse it",
              "- test:" not in pet._prompt_extras() and "switched off" in str(last_tool().get("content"))
              and "use_connection" in names)
        end()

        # ---------------------------------------------------------------- every model's tool format
        schemas = pet.toolbox.schemas()
        new = [s for s in schemas if s["function"]["name"] in ("connection_tools", "use_connection", "create_task",
                                                               "list_tasks", "change_task")]

        def objects_ok(node: object, top: bool = True) -> bool:
            if isinstance(node, dict):
                if node.get("type") == "object" and not top and not node.get("properties"):
                    return False
                return all(objects_ok(v, False) for k, v in node.items() if k != "required")
            if isinstance(node, list):
                return all(objects_ok(v, False) for v in node)
            return True
        claude = anthropic_client.tools_for_claude(schemas)
        gpt = openai_client.tools_for_responses(schemas)
        calls = parse_text_tool_calls('<tool_call>{"name": "use_connection", "arguments": {"connection": "github", '
                                      '"tool": "get_me", "arguments": "{\\"x\\": 1}"}}</tool_call>',
                                      set(pet.toolbox.names()))
        check("every model gets the new tools in its own format (Claude, ChatGPT, Ollama/Copilot as they are), "
              "no empty nested objects (some models refuse those); a local model's text tool call works too",
              len(new) == 5 and all(objects_ok(s["function"]["parameters"]) for s in new)
              and {t["name"] for t in claude} >= {"use_connection", "create_task"}
              and {t["name"] for t in gpt} >= {"use_connection", "create_task"} and json.dumps(schemas)
              and calls and calls[0]["name"] == "use_connection" and calls[0]["arguments"]["arguments"] == '{"x": 1}',
              str(calls))

        # ---------------------------------------------------------------- skills
        src = TEST / "src" / "pdf-helper"
        (src / "reference").mkdir(parents=True)
        (src / "scripts").mkdir()
        (src / "SKILL.md").write_text("---\nname: pdf-helper\ndescription: >\n  Fill in PDF forms. Use when the user "
                                      "has a PDF form\n  to fill.\n---\n# PDF forms\nRead reference/forms.md first.\n",
                                      encoding="utf-8")
        (src / "reference" / "forms.md").write_text("Field names are case-sensitive.", encoding="utf-8")
        (src / "scripts" / "fill.py").write_text("print('x')", encoding="utf-8")
        check("no skills: their tools aren't offered", "use_skill" not in pet.toolbox.names())
        s = skills.add_folder(src)
        sk_prompt = pet._prompt_extras()
        check("a skill folder is added (name and folded description from SKILL.md); the prompt lists it",
              s.name == "pdf-helper" and "- pdf-helper: Fill in PDF forms. Use when the user has a PDF form to fill."
              in sk_prompt and "use_skill" in pet.toolbox.names(), sk_prompt[-200:])
        ai_calls("use_skill", {"name": "pdf-helper"})
        res = str(last_tool().get("content"))
        check("use_skill: its instructions, its files, and that scripts can't run here (no card needed)",
              "Read reference/forms.md first." in res and "reference/forms.md" in res and "can't be run" in res,
              res[:200])
        ai_calls("read_skill_file", {"skill": "pdf-helper", "path": "reference/forms.md"})
        good = str(last_tool().get("content"))
        bad = []
        for path in ("../../keys.dat", "C:\\Windows\\win.ini", "scripts/../../x.md"):
            ai_calls("read_skill_file", {"skill": "pdf-helper", "path": path})
            bad.append(str(last_tool().get("content")))
        check("read_skill_file reads its files - never outside its folder", "case-sensitive" in good
              and all(b.startswith("error") for b in bad), str([b[:50] for b in bad]))
        end()
        evil = TEST / "evil.zip"
        with zipfile.ZipFile(evil, "w") as z:
            z.writestr("x/SKILL.md", "---\nname: x\ndescription: y\n---\nhi")
            z.writestr("../outside.txt", "nope")
        try:
            skills.add_zip(evil)
            zip_ok = False
        except skills.SkillError:
            zip_ok = not (TEST / "roaming" / "PixelCat" / "outside.txt").exists()
        good_zip = TEST / "good.skill"
        with zipfile.ZipFile(good_zip, "w") as z:
            z.writestr("notes/SKILL.md", "---\nname: notes\ndescription: Keep notes tidy.\n---\nUse headings.")
        s2 = skills.add_zip(good_zip)
        check("a .zip/.skill with paths outside is refused; a good one is added", zip_ok and s2.name == "notes")
        pet._skill_menu("skill:on:1")                                    # (sorted: notes, pdf-helper)
        ai_calls("use_skill", {"name": "pdf-helper"})
        off = str(last_tool().get("content"))
        check("a skill switched off: not in the prompt, use_skill says so",
              "pdf-helper" not in pet._prompt_extras() and "switched off" in off and "- notes:" in pet._prompt_extras(),
              off[:100])
        end()
        pet._skill_menu("skill:remove:0")
        pops[-1].answered.emit(True)
        check("removing a skill (after asking) deletes its folder",
              [x.name for x in skills.scan()] == ["pdf-helper"] and not (skills.folder() / "notes").exists())

        # ---------------------------------------------------------------- long-term tasks
        pet.saved.auto_mode = True
        pet.chat_model = None
        ai_calls("create_task", {"title": "Morning mail", "instruction": "Look at my Outlook inbox and tell me what's "
                                 "important.", "when": "schedule", "time": "09:00", "days": "weekdays"})
        asked = chat.choice_label.text() if chat._choice_cb is not None else ""
        check("create_task always shows the approval card - even in auto mode - with ON ITS OWN / ASK FIRST",
              "New long-term task" in asked and "every weekday at 09:00" in asked
              and [b.text() for b in chat._choice_btns] == ["YES, ASK FIRST", "YES, ON ITS OWN", "NO"], asked[:120])
        n = len(sent)
        chat._chose("auto")
        pump(lambda: len(sent) > n)
        t1 = next((t for t in pet.tasks.tasks if t.title == "Morning mail"), None)
        pump(lambda: any(w.task == (t1.id if t1 else -1) for w in pet.watches.all()), 10)
        check("approved 'on its own': kept, its time watched (not among wait_for's watches), the AI told",
              t1 is not None and t1.auto and any(w.task == t1.id for w in pet.watches.all())
              and not any(w.task for w in pet.watches.active()) and "Set up long-term task" in
              str(last_tool().get("content")), str(last_tool().get("content"))[:120])
        ai_calls("create_task", {"title": "x", "instruction": "y", "when": "schedule"})
        bad = str(last_tool().get("content"))
        ai_calls("create_task", {"title": "Nope", "instruction": "y", "when": "schedule", "every_minutes": 30})
        chat._chose("no")
        pump(lambda: "declined" in str(last_tool().get("content")))
        check("a task that can't work: the AI gets why; declined: nothing kept",
              bad.startswith("error") and "time" in bad and not any(t.title == "Nope" for t in pet.tasks.tasks))
        end()
        pet.saved.auto_mode = False

        chat.reset()
        pet.history[:] = [{"role": "user", "content": "Plan my weekend"}, {"role": "assistant", "content": "Sure!"}]
        chat.add("user", "Plan my weekend")
        chat.add("cat", "Sure!")
        before_msgs = [(m.role, m.text) for m in chat.msgs]
        before_hist = pet.history
        n = len(sent)
        pet._on_watch_fired(Watch(990, "time", "task: Morning mail", task=t1.id), "It is 09:00 now.", False)
        pump(lambda: len(sent) > n, 10)
        shown = [m.text for m in chat.msgs]
        first = pet.history[0] if pet.history else {}
        check("a task runs in a chat of its own: the user's chat put aside (said so), the AI gets the instruction",
              pet._task_run == t1.id and any("Long-term task “Morning mail”" in x for x in shown)
              and any("put aside" in x for x in shown) and first.get("_task") == t1.id
              and "Outlook inbox" in str(first.get("content")) and pet.history is not before_hist, str(shown[:2]))
        check("...in its work mode (background), allowed to act on its own", pet.agent.background is True
              and pet._auto_on() is True)
        web = next(x for x in pet._conns() if x.url.endswith(f"{port1}/mcp"))
        ai_calls("use_connection", {"connection": web.id, "tool": "make_note", "arguments": '{"text": "hi"}'})
        check("...so a tool runs without a card", chat._confirm_cb is None
              and "noted" in str(last_tool().get("content")), str(last_tool().get("content"))[:80])
        chat.begin_cat()
        chat.append_cat("Two important mails: the invoice and Anna's question.")
        chat.end_cat()
        pet.history.append({"role": "assistant", "content": "Two important mails: the invoice and Anna's question."})
        end()
        idx = pet.chats.index()
        run_chat = next((i for i in idx if i.title == "🗓 Morning mail"), None)
        check("the run ends: saved in the chat history as '🗓 Morning mail', the user told what came of it",
              run_chat is not None and t1.runs == 1 and t1.last_chat == run_chat.id and "invoice" in t1.last_result
              and ("🗓 Morning mail", "Two important mails: the invoice and Anna's question.") in told,
              str([i.title for i in idx]))
        check("...and the user's chat is back exactly as it was",
              [(m.role, m.text) for m in chat.msgs] == before_msgs and pet.history is before_hist
              and pet._task_run == 0 and pet._auto_on() is False)

        n = len(sent)
        pet._change_task(t1.id, "run_now")
        pump(lambda: len(sent) > n, 10)
        chat.input.setText("and the spam folder?")
        chat._send()
        end()
        check("talking in a task's chat while it runs: that chat stays open afterwards",
              any("spam folder" in m.text for m in chat.msgs) and pet._task_run == 0)

        pet.saved.auto_mode = False
        t2 = Task(pet.tasks.new_id(), "Ask first", "Make a note saying hi", "schedule", every=30, auto=False,
                  mode="foreground")
        pet.tasks.add(t2)
        n = len(sent)
        pet._change_task(t2.id, "run_now")
        pump(lambda: len(sent) > n, 10)
        ai_calls("use_connection", {"connection": web.id, "tool": "make_note", "arguments": '{"text": "x"}'})
        check("a task approved 'ask first' asks before each action (in the foreground mode it was set up with)",
              "make_note" in card() and pet.agent.background is False)
        chat._answer("no")
        pump(lambda: True, 0.2)
        end()

        from pixelcat.desktop import system
        real_locked = system.session_locked
        system.session_locked = lambda: True                                # type: ignore[assignment]
        t3 = Task(pet.tasks.new_id(), "Bg", "check GitHub", "schedule", every=60, auto=True, mode="background")
        pet.tasks.add(t3)
        n = len(sent)
        pet._change_task(t2.id, "run_now")
        pet._change_task(t3.id, "run_now")
        pump(lambda: len(sent) > n, 10)
        check("PC locked: a background task runs, a foreground one waits for the user",
              pet._task_run == t3.id and any(w.task == t2.id for w, _d, _t in pet._wakes))
        end()
        system.session_locked = real_locked                                 # type: ignore[assignment]
        pump(lambda: pet._task_run == t2.id, 10)
        end()
        pet._wakes.clear()

        inbox = TEST / "inbox"
        inbox.mkdir()
        t4 = Task(pet.tasks.new_id(), "Sort inbox", "Sort the new file", "file", path=str(inbox), repeat=False,
                  auto=True)
        pet.tasks.add(t4)
        pump(lambda: any(w.task == t4.id for w in pet.watches.all()), 10)
        n = len(sent)
        (inbox / "report.pdf").write_bytes(b"%PDF-1.4 test" * 100)
        ok = pump(lambda: pet._task_run == t4.id, 30)
        detail = str(pet.history[0].get("content")) if pet.history else ""
        check("a file trigger end to end: a new file in the folder starts the task (the watch thread, no model)",
              ok and "report.pdf" in detail, detail[:160])
        end()
        check("...a task for once is gone after its run", pet.tasks.get(t4.id) is None)

        pet._task_menu(f"task:on:{t1.id}")
        paused = not t1.enabled and not any(w.task == t1.id for w in pet.watches.all())
        pet._task_menu(f"task:on:{t1.id}")
        pump(lambda: any(w.task == t1.id for w in pet.watches.all()), 10)
        pet._task_menu(f"task:auto:{t1.id}")
        check("the menu: pause (its watch stops) and resume; 'acts on its own' can be switched off",
              paused and t1.enabled and t1.auto is False)
        ai_calls("list_tasks", {})
        lst = str(last_tool().get("content"))
        ai_calls("change_task", {"id": t2.id, "action": "delete"})
        asked = card()
        answer("yes")
        check("list_tasks shows them; deleting one via the AI asks first",
              "Morning mail" in lst and "every weekday at 09:00" in lst and "DELETE" in asked
              and pet.tasks.get(t2.id) is None, lst[:160])
        end()

        # ---------------------------------------------------------------- work mode (a workspace folder)
        from pixelcat.llm.tools import workspace_problem

        ws = TEST / "ws"
        ws.mkdir()
        bad = {"a whole drive": Path("C:\\"), "Pixel Cat's data": TEST / "roaming", "Windows": Path(
            os.environ.get("WINDIR", r"C:\Windows")), "the user folder": Path.home()}
        why = {k: workspace_problem(v) for k, v in bad.items()}
        check("a workspace can't be a whole drive, hold Pixel Cat's own data (keys), be a Windows folder or the whole "
              "user folder - a normal folder can", all(why.values()) and workspace_problem(ws) is None, str(why))
        pet.new_chat()
        chat.pick_folder = lambda start="": str(ws)                         # type: ignore[method-assign]  (no dialog)
        chat.work_toggled.emit()
        sys_prompt = build_system_prompt(pet.toolbox.names(), "Pixel", False, pet._prompt_extras())
        check("the Work chip: a folder is picked, the chat shows it (chip on, the bar above the message box) and "
              "the prompt names it", pet.workspace == str(ws) and chat.work_btn.isChecked()
              and chat.work_bar.isVisibleTo(chat) and "ws" in chat.work_bar.text() and "WORKSPACE" in sys_prompt
              and str(ws) in sys_prompt and "a task" in chat.input.placeholderText(), chat.work_bar.text()[:80])
        pet.saved.auto_mode = False
        ai_calls("write_file", {"path": "notes.md", "content": "# Plan\nfind the cat food\n"})
        ai_calls("edit_file", {"path": "notes.md", "old": "cat food", "new": "cat treats"})
        ai_calls("make_folder", {"path": "src"})
        ai_calls("move_file", {"path": "notes.md", "to": "src"})
        ai_calls("write_file", {"path": "src/notes.md", "content": "replaced\n", "overwrite": True})
        check("inside the workspace (auto mode off): write, edit, make a folder, move, overwrite - no card at all; "
              "paths without a folder are in the workspace", chat._confirm_cb is None
              and (ws / "src" / "notes.md").read_text(encoding="utf-8") == "replaced\n" and not (ws / "notes.md").exists(),
              str(last_tool().get("content"))[:100])
        (ws / "src" / "app.py").write_text("def feed():\n    return 'treats'\n", encoding="utf-8")
        ai_calls("list_files", {"folder": ".", "recursive": True})
        lst = str(last_tool().get("content"))
        ai_calls("search_in_files", {"text": "TREATS", "pattern": "*.py"})
        found = str(last_tool().get("content"))
        check("list_files '.' recursive and search_in_files look through the workspace (no card)",
              "src/" in lst and "src/app.py" in lst and "src/notes.md" in lst and "src/app.py:2:" in found
              and chat._confirm_cb is None, f"{lst[:80]} | {found[:80]}")
        ai_calls("delete_file", {"path": "src"})
        backups = list((TEST / "roaming" / "PixelCat" / "backups").glob("*_src"))
        check("delete_file in the workspace: no card, the folder is gone - and a copy of it is in the backups",
              chat._confirm_cb is None and not (ws / "src").exists() and backups
              and (backups[0] / "app.py").is_file(), str(last_tool().get("content"))[:120])
        ai_calls("delete_file", {"path": "."})
        check("...but never the workspace itself", "never delete" in str(last_tool().get("content")) and ws.is_dir())
        # ---------------------------------------------------------------- git in the workspace
        gitcfg = TEST / "gitconfig"                      # (the user's own git settings are never used or touched)
        gitcfg.write_text("", encoding="utf-8")
        os.environ["GIT_CONFIG_GLOBAL"], os.environ["GIT_CONFIG_NOSYSTEM"] = str(gitcfg), "1"
        for cmd in ("init -b main", 'config user.name "Test Cat"', "config user.email cat@example.com"):
            ai_calls("git", {"command": cmd})
        (ws / "a.txt").write_text("one\n", encoding="utf-8")
        ai_calls("git", {"command": "add -A"})
        ai_calls("git", {"command": 'commit -m "First commit"'})
        ai_calls("git", {"command": "log --oneline"})
        glog = str(last_tool().get("content"))
        check("git in the workspace: init, config user, add, commit (no editor opens), log - no card at all",
              chat._confirm_cb is None and "First commit" in glog, glog[:160])
        refused = []
        for cmd in ("-c core.hooksPath=x status", "config core.hooksPath .hooks", "difftool", "rebase -i HEAD~1",
                    "credential fill", "clone --config core.fsmonitor=calc https://example.com/x.git",
                    "remote add evil ext::sh -c calc", "myalias", "submodule foreach calc"):
            ai_calls("git", {"command": cmd})
            refused.append(str(last_tool().get("content")).startswith("error"))
        check("git never runs: its own -c, settings that run programs (hooks), difftool, rebase -i, credential "
              "(passwords), clone --config, ext:: addresses, aliases, submodule foreach",
              all(refused) and chat._confirm_cb is None, str(refused))
        (ws / "a.txt").write_text("changed but not committed\n", encoding="utf-8")
        (ws / "new.txt").write_text("brand new\n", encoding="utf-8")
        ai_calls("git", {"command": "reset --hard"})
        r1 = str(last_tool().get("content"))
        ai_calls("git", {"command": "clean -fd"})
        gb = sorted((TEST / "roaming" / "PixelCat" / "backups").glob("*_git_ws"))
        check("throwing work away in the workspace (reset --hard, clean -fd): no card - but a copy of the changed and "
              "new files goes to the backups first",
              chat._confirm_cb is None and (ws / "a.txt").read_text(encoding="utf-8") == "one\n"
              and not (ws / "new.txt").exists() and any((g / "a.txt").is_file() and (g / "a.txt").read_text(
                  encoding="utf-8") == "changed but not committed\n" and (g / "new.txt").is_file() for g in gb),
              r1[:160])
        ai_calls("git", {"command": "remote add origin https://cat:s3cr3t-token@example.com/repo.git"})
        ai_calls("git", {"command": "remote -v"})
        rem = str(last_tool().get("content"))
        check("passwords in addresses never reach the model (or the log): https://***@...",
              "s3cr3t" not in rem and "***@example.com" in rem, rem[:120])
        ai_calls("git", {"command": "push origin main"})
        shown = html.unescape(card())
        answer("no")
        pet.saved.auto_mode = True
        ai_calls("git", {"command": "push --force origin main"})
        forced = html.unescape(card())
        answer("no")
        pet.saved.auto_mode = False
        check("push is asked even in the workspace (it sends commits to a server); a force push even in auto mode",
              "sends your commits" in shown and "FORCE" in forced, f"{shown[:80]} | {forced[:80]}")
        ai_calls("write_file", {"path": ".git/hooks/pre-commit", "content": "calc"})
        check("the file tools never write into .git (a hook there would make git run programs)",
              "git's own folder" in str(last_tool().get("content")) and not (ws / ".git" / "hooks" / "pre-commit").exists())
        other = TEST / "other-repo"
        other.mkdir()
        ai_calls("git", {"command": "status", "folder": str(other)})
        outside = html.unescape(card())
        answer("no")
        check("git in a folder outside the workspace: asked first (also just reading)",
              "outside your workspace" in outside and not chat.always_btn.isVisibleTo(chat), outside[:120])
        os.environ.pop("GIT_CONFIG_GLOBAL", None)
        os.environ.pop("GIT_CONFIG_NOSYSTEM", None)
        pet.saved.auto_mode = True
        target = Path(pet.toolbox._to_path("documents/pixelcat-workspace-test.txt"))
        ai_calls("write_file", {"path": "documents/pixelcat-workspace-test.txt", "content": "x"})
        shown = html.unescape(card())
        answer("no")
        check("files outside the workspace: asked first - also in auto mode, and without ALWAYS; NO = nothing happens",
              "outside your workspace" in shown and not chat.always_btn.isVisibleTo(chat) and not target.exists()
              and "declined" in str(last_tool().get("content")), shown[:120])
        pet.saved.auto_mode = False
        end()
        pet.history.append({"role": "user", "content": "tidy up my workspace"})
        pet.save()
        cid = pet._chat_id
        pet.new_chat()
        fresh = pet.workspace is None and not chat.work_btn.isChecked() and not chat.work_bar.isVisibleTo(chat)
        pet.open_saved_chat(cid or "")
        check("each chat keeps its own workspace: a new chat starts in chat mode, the saved one opens in its folder "
              "again", fresh and pet.workspace == str(ws) and chat.work_btn.isChecked() and pet.toolbox.workspace == ws)
        st = pet._stash_chat()
        pet._fresh_conversation()
        aside = pet.workspace is None
        pet._restore_chat(st)
        check("a long-term task's run works in chat mode; the user's chat comes back with its workspace",
              aside and pet.workspace == str(ws))
        pet._local_command("/chat")
        check("/chat (or the bar's 'Back to chat') leaves work mode", pet.workspace is None
              and pet.toolbox.workspace is None and "WORKSPACE" not in pet._prompt_extras())
        pet.new_chat()

        # ---------------------------------------------------------------- the save
        pet.save()
        st = persistence.load_state()
        from dataclasses import asdict
        dump = json.dumps(asdict(st), default=str)
        keys_raw = (TEST / "roaming" / "PixelCat" / "keys.dat").read_bytes()
        check("the save keeps connections and tasks - but no token, sign-in or secret value (those: keys.dat, "
              "encrypted)", any(d.get("id") == "github" for d in st.connections) and any(
                  d.get("title") == "Morning mail" for d in st.tasks) and "tok-abc" not in dump
              and "s3cret" not in dump and "token-1" not in dump and b"tok-abc" not in keys_raw
              and pet.hub.secrets.token("github") == "tok-abc")
        check("an exported progress file carries none of it",
              not {"connections", "tasks", "skills_off"} & set(persistence.progress_of(st)))
        pet._conn_menu("conn:remove:test")
        pops[-1].answered.emit(True)
        pump(lambda: pet.creds.get("mcp:test") is None, 10)
        check("removing a connection (after asking) deletes its secrets and its ALWAYS approvals",
              pet._conn("test") is None and pet.creds.get("mcp:test") is None
              and not any(k.startswith("conn:test:") for k in pet.saved.auto_approved_tools))
    finally:
        try:
            pet.hub.shutdown()
        except Exception:  # noqa: BLE001
            pass
        for p in servers:
            p.kill()
        import winreg
        for key in (persistence.REG_PATH, r"Software\PixelCatConnTest"):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
            except OSError:
                pass
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed", flush=True)
    return 0 if not failed else 1


if __name__ == "__main__":
    rc = main()
    os._exit(rc)
