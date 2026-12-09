"""Connections: MCP servers the chat's AI can use - GitHub, GitLab, any MCP server online, or a
program on this PC that speaks MCP.

* Only the user adds, changes or removes a connection (the chat's menu -> Connections).  The AI
  only uses what is there, through two of the cat's own tools - ``connection_tools`` (what a
  connection offers) and ``use_connection`` (call one of its tools, behind the usual permission
  card) - so it works the same with every model, local or online.
* The official MCP Python SDK (``mcp``) does the talking: Streamable HTTP (URLs ending in ``/sse``:
  the older SSE transport) and stdio (a program: no console window, ended with its process tree).
* Secrets - access tokens, a sign-in (OAuth with dynamic client registration, in the browser),
  extra headers and environment values for programs - live only in keys.dat (``mcp:<id>``),
  never in the save, the log or a tool result.
* A connection opens on first use and closes after ``IDLE`` seconds without use.
* What a server returns is information from outside, never instructions (the prompt says so).
* Everything here blocks: call it from a worker thread, never the GUI thread.
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import re
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, AsyncIterator, Callable
from urllib.parse import parse_qs, urlparse

from .. import __version__, paths

log = logging.getLogger(__name__)

IDLE = 15 * 60                  # an unused connection closes after this many seconds
CONNECT_TIMEOUT = 120.0         # (npx/uvx may download the server the first time)
CALL_TIMEOUT = 180.0
SIGN_IN_TIMEOUT = 300.0
MAX_RESULT_CHARS = 20_000
MAX_LISTED = 40                 # tools per connection_tools answer
MAX_CONNECTIONS = 12
CALLBACK_PORT = 33418           # the browser sign-in comes back here (another free port if it's taken)
KINDS = ("http", "stdio")
AUTHS = ("none", "token", "oauth")

PRESETS: dict[str, dict[str, Any]] = {
    "github": {"name": "GitHub", "kind": "http", "url": "https://api.githubcopilot.com/mcp/", "auth": "token",
               "about": "GitHub: repositories, files, issues, pull requests, Actions, code search",
               "token_page": "https://github.com/settings/personal-access-tokens/new"},
    "gitlab": {"name": "GitLab", "kind": "http", "url": "https://gitlab.com/api/v4/mcp", "auth": "oauth",
               "about": "GitLab: projects, issues and work items, merge requests, pipelines, repository files"},
}


class ConnError(Exception):
    """A connection didn't work - the message is for the user and the AI (no secrets in it)."""


class NeedsSignIn(ConnError):
    """The server wants a sign-in in the browser (only the user starts that, from the menu)."""


class NeedsToken(ConnError):
    """The server wants an access token the user hasn't given (or it was refused)."""


class _QuietSignIn(logging.Filter):
    """The SDK logs a traceback when a sign-in is needed - that's expected here (the user is told)."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (record.exc_info and isinstance(record.exc_info[1], NeedsSignIn))


logging.getLogger("mcp.client.auth.oauth2").addFilter(_QuietSignIn())


# ------------------------------------------------------------------ what a connection is
_ID_RE = re.compile(r"[^a-z0-9_-]+")


def slug(name: str) -> str:
    s = _ID_RE.sub("-", name.strip().lower()).strip("-")[:24]
    return s or "server"


@dataclass
class Connection:
    id: str                       # short and unique: "github", "gitlab", "files"...
    name: str                     # shown to the user and the AI
    kind: str = "http"            # http | stdio
    url: str = ""                 # http
    auth: str = "none"            # http: none | token | oauth
    command: str = ""             # stdio: the program
    args: list[str] = field(default_factory=list)
    env: list[str] = field(default_factory=list)       # stdio: names of environment values (values: keys.dat)
    cwd: str = ""
    about: str = ""               # what it is for (the AI reads it)
    enabled: bool = True
    preset: str = ""              # github | gitlab | ""
    added: float = field(default_factory=time.time)
    tools: int = 0                # how many tools it had the last time (the menu shows it)
    status: str = ""              # the last connect result ("" = not tried yet)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Any) -> "Connection | None":
        if not isinstance(d, dict):
            return None
        keys = set(cls.__dataclass_fields__)
        try:
            c = cls(**{k: v for k, v in d.items() if k in keys})
        except TypeError:
            return None
        if not isinstance(c.id, str) or slug(c.id) != c.id or c.kind not in KINDS or c.auth not in AUTHS:
            return None
        c.name = str(c.name or c.id)[:40]
        c.args = [str(a) for a in c.args] if isinstance(c.args, list) else []
        c.env = [str(a) for a in c.env] if isinstance(c.env, list) else []
        c.enabled = c.enabled is not False
        try:
            check_url(c.url) if c.kind == "http" else None
        except ConnError:
            return None
        if c.kind == "stdio" and not str(c.command).strip():
            return None
        return c

    def where(self) -> str:
        """Where it lives, for the user: the server's host, or the program."""
        if self.kind == "http":
            return urlparse(self.url).netloc or self.url
        return " ".join([self.command] + self.args)[:80]


def check_url(url: str) -> str:
    """An MCP server's address: https - or http only on this PC (a local test server)."""
    u = urlparse(str(url).strip())
    local = (u.hostname or "") in ("localhost", "127.0.0.1", "::1")
    if u.scheme not in ("https", "http") or not u.netloc or (u.scheme == "http" and not local):
        raise ConnError("The address must start with https:// (http:// only for a server on this PC).")
    return str(url).strip()


def split_command(line: str) -> list[str]:
    """A command line split like Windows does it (quotes, backslashes)."""
    line = line.strip()
    if not line:
        return []
    shell32 = ctypes.windll.shell32
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    shell32.CommandLineToArgvW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    n = ctypes.c_int(0)
    arr = shell32.CommandLineToArgvW(line, ctypes.byref(n))
    if not arr:
        return line.split()
    try:
        return [arr[i] for i in range(n.value)]
    finally:
        ctypes.windll.kernel32.LocalFree(arr)


def from_json(text: str) -> list[tuple[Connection, dict[str, str], dict[str, str]]]:
    """Connections from pasted JSON - the ``mcpServers`` / ``servers`` format most MCP servers
    document.  Returns (connection, secret environment values, secret headers) for each."""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ConnError(f"That isn't valid JSON ({exc.msg}, line {exc.lineno}).") from None
    servers: Any = None
    if isinstance(data, dict):
        nested = data.get("mcp")
        servers = (data.get("mcpServers") or data.get("servers")
                   or (nested.get("servers") if isinstance(nested, dict) else None))
        if servers is None and ("command" in data or "url" in data):
            servers = {"server": data}
    if not isinstance(servers, dict) or not servers:
        raise ConnError('No servers in it - paste the part with "mcpServers" (or one server with "command" / "url").')
    out = []
    for name, spec in servers.items():
        if not isinstance(spec, dict):
            continue
        env = {str(k): str(v) for k, v in (spec.get("env") or {}).items()} if isinstance(spec.get("env"), dict) else {}
        headers = ({str(k): str(v) for k, v in (spec.get("headers") or {}).items()}
                   if isinstance(spec.get("headers"), dict) else {})
        if any("${" in v for v in list(env.values()) + list(headers.values())):
            raise ConnError(f"'{name}' has placeholders like ${{input:...}} - put the real values in before pasting.")
        if spec.get("url") or spec.get("serverUrl"):
            c = Connection(slug(str(name)), str(name)[:40], "http", url=check_url(spec.get("url") or spec["serverUrl"]))
            out.append((c, {}, headers))
        elif spec.get("command"):
            args = spec.get("args") or []
            c = Connection(slug(str(name)), str(name)[:40], "stdio", command=str(spec["command"]),
                           args=[str(a) for a in args] if isinstance(args, list) else [], env=sorted(env),
                           cwd=str(spec.get("cwd") or ""))
            out.append((c, env, {}))
    if not out:
        raise ConnError("No server in it has a \"command\" or a \"url\".")
    return out


# ------------------------------------------------------------------ secrets (keys.dat)
class Secrets:
    """A connection's secrets in keys.dat under ``mcp:<id>``: token, headers, env, oauth."""

    def __init__(self, creds: Any) -> None:
        self.creds = creds

    def get(self, cid: str) -> dict[str, Any]:
        d = self.creds.get(f"mcp:{cid}")
        return dict(d) if isinstance(d, dict) else {}

    def update(self, cid: str, **parts: Any) -> None:
        d = self.get(cid)
        for k, v in parts.items():
            if v in (None, {}, ""):
                d.pop(k, None)
            else:
                d[k] = v
        self.creds.set(f"mcp:{cid}", d or None)

    def forget(self, cid: str) -> None:
        self.creds.set(f"mcp:{cid}", None)

    def token(self, cid: str) -> str:
        return str(self.get(cid).get("token") or "")

    def env(self, cid: str) -> dict[str, str]:
        e = self.get(cid).get("env")
        return {str(k): str(v) for k, v in e.items()} if isinstance(e, dict) else {}

    def headers(self, cid: str) -> dict[str, str]:
        h = self.get(cid).get("headers")
        return {str(k): str(v) for k, v in h.items()} if isinstance(h, dict) else {}

    def oauth(self, cid: str) -> dict[str, Any]:
        o = self.get(cid).get("oauth")
        return dict(o) if isinstance(o, dict) else {}

    def signed_in(self, cid: str) -> bool:
        return bool(self.oauth(cid).get("tokens"))


class _Store:
    """The SDK's token storage, kept in keys.dat."""

    def __init__(self, secrets: Secrets, cid: str, redirect: str) -> None:
        self.secrets, self.cid, self.redirect = secrets, cid, redirect

    def _set(self, **parts: Any) -> None:
        o = self.secrets.oauth(self.cid)
        o.update(parts)
        self.secrets.update(self.cid, oauth=o)

    async def get_tokens(self) -> Any:
        from mcp.shared.auth import OAuthToken

        t = self.secrets.oauth(self.cid).get("tokens")
        try:
            return OAuthToken.model_validate(t) if t else None
        except ValueError:
            return None

    async def set_tokens(self, tokens: Any) -> None:
        self._set(tokens=tokens.model_dump(mode="json", exclude_none=True), at=time.time())

    async def get_client_info(self) -> Any:
        from mcp.shared.auth import OAuthClientInformationFull

        o = self.secrets.oauth(self.cid)
        c = o.get("client")
        if not c or o.get("redirect") != self.redirect:
            return None                               # (registered for another port: register again)
        try:
            return OAuthClientInformationFull.model_validate(c)
        except ValueError:
            return None

    async def set_client_info(self, info: Any) -> None:
        self._set(client=info.model_dump(mode="json", exclude_none=True), redirect=self.redirect)


# ------------------------------------------------------------------ the browser sign-in
class _Callback:
    """A tiny web server on this PC that the browser comes back to after the sign-in."""

    def __init__(self) -> None:
        result: dict[str, str] = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                url = urlparse(self.path)
                if url.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                result.update({k: v[0] for k, v in parse_qs(url.query).items()})
                ok = "code" in result
                body = ("<h2>Pixel Cat is signed in.</h2><p>You can close this tab now.</p>" if ok else
                        "<h2>Pixel Cat isn't signed in.</h2><p>You can close this tab and try again from the "
                        "chat's menu.</p>")
                data = f"<html><body style='font-family:Segoe UI;padding:40px'>{body}</body></html>".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_a: Any) -> None:
                pass

        self.result = result
        self.srv: HTTPServer | None = None
        for port in (CALLBACK_PORT, 0):
            try:
                self.srv = HTTPServer(("127.0.0.1", port), Handler)
                break
            except OSError:
                continue
        if self.srv is None:
            raise ConnError("Couldn't start the sign-in (no free port on this PC).")
        self.srv.timeout = 0.5
        self.redirect = f"http://127.0.0.1:{self.srv.server_address[1]}/callback"

    def wait(self, cancel: threading.Event, timeout: float) -> dict[str, str]:
        assert self.srv is not None
        end = time.time() + timeout
        while not self.result and time.time() < end and not cancel.is_set():
            self.srv.handle_request()
        if cancel.is_set():
            raise ConnError("The sign-in was cancelled.")
        if "code" not in self.result:
            why = self.result.get("error_description") or self.result.get("error")
            raise ConnError(f"The sign-in didn't work ({why})." if why else "The sign-in timed out - try again.")
        return dict(self.result)

    def close(self) -> None:
        if self.srv is not None:
            self.srv.server_close()


@dataclass
class _Interactive:
    callback: _Callback
    cancel: threading.Event
    open_url: Callable[[str], Any]


# ------------------------------------------------------------------ results
@dataclass
class ToolInfo:
    name: str
    description: str
    schema: dict[str, Any]
    read_only: bool | None = None
    destructive: bool | None = None
    title: str = ""


@dataclass
class Output:
    text: str
    images: list[str] = field(default_factory=list)
    error: bool = False


def _tool_info(t: Any) -> ToolInfo:
    ann = getattr(t, "annotations", None)
    title = getattr(t, "title", None) or (getattr(ann, "title", None) if ann else None) or ""
    return ToolInfo(str(t.name), str(t.description or "").strip(), dict(t.input_schema or {}),
                    getattr(ann, "read_only_hint", None) if ann else None,
                    getattr(ann, "destructive_hint", None) if ann else None, str(title))


def _output(res: Any) -> Output:
    texts: list[str] = []
    images: list[str] = []
    for block in res.content or []:
        kind = getattr(block, "type", "")
        if kind == "text":
            texts.append(block.text)
        elif kind == "image":
            if str(block.mime_type).lower() in ("image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp"):
                images.append(block.data)
            else:
                texts.append(f"[a picture ({block.mime_type}) - not shown]")
        elif kind == "audio":
            texts.append("[an audio clip - not played]")
        elif kind == "resource_link":
            texts.append(f"[link: {getattr(block, 'name', '') or ''} {getattr(block, 'uri', '')}]".strip())
        elif kind == "resource":
            r = block.resource
            texts.append(getattr(r, "text", None) or f"[a file: {getattr(r, 'uri', '')} - binary, not shown]")
    if res.structured_content is not None and not texts:
        texts.append(json.dumps(res.structured_content, ensure_ascii=False, default=str))
    text = "\n".join(t for t in texts if t) or ("(no text)" if not images else "")
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + f"\n...(shortened - {len(text):,} characters in all)"
    return Output(text, images[:4], bool(res.is_error))


def _type_of(s: Any) -> str:
    if not isinstance(s, dict):
        return "any"
    if "enum" in s and isinstance(s["enum"], list):
        return "|".join(json.dumps(v, ensure_ascii=False) for v in s["enum"][:8])
    t = s.get("type")
    if isinstance(t, list):
        t = "|".join(str(x) for x in t if x != "null") or "any"
    if t == "array":
        return _type_of(s.get("items")) + "[]"
    if t == "object" and isinstance(s.get("properties"), dict):
        inner = ", ".join(f"{k}: {_type_of(v)}" for k, v in list(s["properties"].items())[:6])
        return "{" + inner + ("…" if len(s["properties"]) > 6 else "") + "}"
    if not t:
        for key in ("anyOf", "oneOf"):
            if isinstance(s.get(key), list):
                return "|".join(_type_of(x) for x in s[key][:4] if not (isinstance(x, dict) and x.get("type") == "null"))
    return str(t or "any")


def args_line(schema: dict[str, Any]) -> str:
    """A tool's arguments in one short line: name*: type (* = required)."""
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(props, dict) or not props:
        return "(no arguments)"
    req = set(schema.get("required") or [])
    return ", ".join(f"{k}{'*' if k in req else ''}: {_type_of(v)}" for k, v in props.items())


def describe_tools(conn: Connection, tools: list[ToolInfo], search: str = "", tool: str = "") -> str:
    """What connection_tools tells the AI."""
    if tool:
        hit = next((t for t in tools if t.name == tool), None) or next(
            (t for t in tools if t.name.lower() == tool.lower()), None)
        if hit is None:
            close = [t.name for t in tools if tool.lower() in t.name.lower()][:10]
            raise ConnError(f"{conn.name} has no tool '{tool}'" + (f" - maybe: {', '.join(close)}" if close else ""))
        kind = "read-only" if hit.read_only else "changes things"
        return (f"{conn.name} -> {hit.name} ({kind})\n{hit.description[:2000]}\n"
                f"Arguments (JSON schema): {json.dumps(hit.schema, ensure_ascii=False)[:6000]}")
    words = [w for w in search.lower().split() if w]
    hits = [t for t in tools if all(w in (t.name + " " + t.description).lower() for w in words)] if words else tools
    head = f"{conn.name}: {len(tools)} tools" + (f", {len(hits)} match '{search}'" if words else "")
    if not hits:
        return head + ". Search with other words, or leave search empty for all of them."
    lines = [head + ". Arguments: name*: type (* = required). Call: use_connection(connection, tool, arguments)."]
    for t in hits[:MAX_LISTED]:
        desc = " ".join(t.description.split())
        desc = desc[:160] + ("…" if len(desc) > 160 else "")
        tag = " [read-only]" if t.read_only else ""
        lines.append(f"- {t.name}{tag}: {desc} | {args_line(t.schema)}")
    if len(hits) > MAX_LISTED:
        lines.append(f"...and {len(hits) - MAX_LISTED} more - narrow it with search.")
    lines.append("Pass arguments as a JSON object, e.g. arguments='{\"a\": 1}'.")
    return "\n".join(lines)


# ------------------------------------------------------------------ errors in words
def _leaves(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        return [x for e in exc.exceptions for x in _leaves(e)]
    out = [exc]
    if exc.__cause__ is not None and exc.__cause__ is not exc:
        out += _leaves(exc.__cause__)
    return out


def friendly(conn: Connection, exc: BaseException, http_status: int = 0) -> ConnError:
    """Any failure as a ConnError with words for the user (and the AI).  ``http_status``: the last
    HTTP error the server answered with (the SDK reports those without the status)."""
    leaves = _leaves(exc)
    for e in leaves:
        if isinstance(e, ConnError):
            return e
    for e in leaves:
        status = getattr(getattr(e, "response", None), "status_code", None)
        if status is None and type(e).__name__ == "MCPError" and http_status >= 400:
            status = http_status
        name = type(e).__name__
        if status == 401 or "OAuth" in name:
            if conn.auth == "oauth":
                return NeedsSignIn(f"{conn.name} needs you to sign in again (the chat's menu -> Connections).")
            if conn.auth == "none":
                return NeedsToken(f"{conn.name} wants a sign-in or an access token (401).")
            return NeedsToken(f"{conn.name} refused the access token (401) - it may be wrong or expired.")
        if status == 403:
            return ConnError(f"{conn.name} refused it (403 Forbidden) - the token or sign-in may lack the rights "
                             "for this, or the server is turned off for your account.")
        if status in (404, 405):
            return ConnError(f"There is no MCP server at {conn.url} ({status}).")
        if isinstance(status, int) and status >= 500:
            return ConnError(f"{conn.name}'s server has a problem right now ({status}) - try again later.")
        if name in ("ConnectError", "ConnectTimeout"):
            return ConnError(f"Can't reach {conn.where()} - no internet, or the address is wrong.")
        if isinstance(e, FileNotFoundError) or (isinstance(e, OSError) and conn.kind == "stdio"):
            return ConnError(f"Couldn't start '{conn.command}' - is it installed? ({e})")
        if isinstance(e, (TimeoutError, asyncio.TimeoutError)):
            return ConnError(f"{conn.name} didn't answer in time.")
    e = leaves[-1] if leaves else exc
    text = str(e).strip() or type(e).__name__
    if conn.kind == "stdio" and ("closed" in text.lower() or "EndOfStream" in type(e).__name__):
        text += f" - the program ended; its messages are in {log_path(conn.id)}"
    return ConnError(f"{conn.name}: {text[:300]}")


def log_path(cid: str) -> Any:
    folder = paths.data_dir() / "mcp-logs"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{cid}.log"


# ------------------------------------------------------------------ the hub
def _sig(conn: Connection) -> str:
    """What makes a connection different (a change means: connect again)."""
    return json.dumps(conn.to_dict() | {"tools": 0, "status": "", "enabled": True, "about": ""}, sort_keys=True)


class _Live:
    """One open connection: a task that holds the session and does what is queued."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn
        self.sig = _sig(conn)
        self.queue: asyncio.Queue[Any] = asyncio.Queue()
        self.task: asyncio.Task[Any] | None = None
        self.instructions = ""
        self.http_status = 0                         # the last HTTP error (for the message)


class Hub:
    """Opens connections and does what the AI (or the menu) asks of them."""

    def __init__(self, creds: Any) -> None:
        self.secrets = Secrets(creds)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._live: dict[str, _Live] = {}
        self._tools: dict[str, tuple[str, list[ToolInfo]]] = {}     # id -> (signature, tools)

    # -- the asyncio thread ---------------------------------------------------------------
    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None or self._thread is None or not self._thread.is_alive():
                loop = asyncio.new_event_loop()
                th = threading.Thread(target=loop.run_forever, name="pixelcat-mcp", daemon=True)
                th.start()
                self._loop, self._thread = loop, th
            return self._loop

    def _run(self, coro: Any, timeout: float) -> Any:
        fut = asyncio.run_coroutine_threadsafe(coro, self._ensure_loop())
        try:
            return fut.result(timeout)
        except TimeoutError:
            fut.cancel()
            raise

    # -- public (blocking) ------------------------------------------------------------------
    def list_tools(self, conn: Connection, refresh: bool = False) -> list[ToolInfo]:
        sig = _sig(conn)
        cached = self._tools.get(conn.id)
        if cached and cached[0] == sig and not refresh:
            return cached[1]
        try:
            tools = self._run(self._do(conn, "list", None), CONNECT_TIMEOUT + 30)
        except (TimeoutError, asyncio.TimeoutError):
            raise ConnError(f"{conn.name} didn't answer within {CONNECT_TIMEOUT + 30:.0f} s.") from None
        self._tools[conn.id] = (sig, tools)
        return tools

    def call(self, conn: Connection, tool: str, arguments: dict[str, Any]) -> Output:
        try:
            return self._run(self._do(conn, "call", (tool, arguments)), CONNECT_TIMEOUT + CALL_TIMEOUT)
        except (TimeoutError, asyncio.TimeoutError):
            raise ConnError(f"{conn.name} didn't finish '{tool}' in time.") from None

    def test(self, conn: Connection) -> int:
        """Connect (again) and count its tools."""
        self.close(conn.id)
        return len(self.list_tools(conn, refresh=True))

    def instructions(self, cid: str) -> str:
        live = self._live.get(cid)
        return live.instructions if live else ""

    def cached_tool(self, conn: Connection, name: str) -> ToolInfo | None:
        """A tool as last listed (no connecting - for the permission card); None if not known."""
        cached = self._tools.get(conn.id)
        if not cached or cached[0] != _sig(conn):
            return None
        return next((t for t in cached[1] if t.name == name), None)

    def sign_in(self, conn: Connection, cancel: threading.Event,
                open_url: Callable[[str], Any] | None = None) -> int:
        """The browser sign-in (OAuth): opens the server's sign-in page and waits for the user
        (at most ``SIGN_IN_TIMEOUT``).  Returns how many tools it has afterwards."""
        self.close(conn.id)
        cb = _Callback()
        inter = _Interactive(cb, cancel, open_url or webbrowser.open)
        try:
            tools = self._run(self._do(conn, "list", None, inter), SIGN_IN_TIMEOUT + CONNECT_TIMEOUT)
        except (TimeoutError, asyncio.TimeoutError):
            raise ConnError("The sign-in timed out - try again.") from None
        finally:
            cb.close()
            self.close(conn.id)          # (later use connects without the browser: it never opens by itself)
        self._tools[conn.id] = (_sig(conn), tools)
        return len(tools)

    def sign_out(self, cid: str) -> None:
        self.close(cid)
        o = self.secrets.oauth(cid)
        o.pop("tokens", None)
        self.secrets.update(cid, oauth=o)
        self._tools.pop(cid, None)

    def forget(self, cid: str) -> None:
        """A connection was removed: close it and drop what is known of it (its secrets: the
        caller drops those right away, see Secrets.forget)."""
        self._tools.pop(cid, None)
        self.close(cid)

    def close(self, cid: str | None = None) -> None:
        """Close one connection (None: all) - a program on this PC ends."""
        if self._loop is None:
            return
        try:
            self._run(self._close(cid), 10)
        except Exception:  # noqa: BLE001
            log.warning("mcp: closing %s took too long", cid or "the connections")

    def shutdown(self) -> None:
        self.close(None)
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)

    # -- inside the loop ----------------------------------------------------------------------
    async def _close(self, cid: str | None) -> None:
        for key in [k for k in list(self._live) if cid is None or k == cid]:
            live = self._live.pop(key)
            if live.task is not None and not live.task.done():
                await live.queue.put(None)
                try:
                    await asyncio.wait_for(asyncio.shield(live.task), 8)
                except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                    live.task.cancel()

    async def _do(self, conn: Connection, op: str, arg: Any, inter: _Interactive | None = None) -> Any:
        live = self._live.get(conn.id)
        if live is not None and (live.task is None or live.task.done() or live.sig != _sig(conn) or inter):
            await self._close(conn.id)
            live = None
        if live is None:
            live = _Live(conn)
            live.task = asyncio.get_running_loop().create_task(self._serve(live, inter))
            self._live[conn.id] = live
        fut = asyncio.get_running_loop().create_future()
        await live.queue.put((op, arg, fut))
        return await fut

    async def _serve(self, live: _Live, inter: _Interactive | None) -> None:
        conn = live.conn
        item: Any = None
        try:
            async with self._client(conn, inter, live) as client:
                live.instructions = str(client.instructions or "")[:1500]
                log.info("mcp: %s connected (%s)", conn.id, conn.where() if conn.kind == "http" else conn.command)
                while True:
                    try:
                        item = await asyncio.wait_for(live.queue.get(), IDLE)
                    except asyncio.TimeoutError:
                        log.info("mcp: %s closed after %d min without use", conn.id, IDLE // 60)
                        break
                    if item is None:
                        break
                    op, arg, fut = item
                    try:
                        if op == "list":
                            res = await self._all_tools(client)
                        else:
                            res = _output(await client.call_tool(arg[0], arg[1] or {}))
                        if not fut.done():
                            fut.set_result(res)
                    except Exception as exc:  # noqa: BLE001 - handed to the caller
                        if not fut.done():
                            fut.set_exception(friendly(conn, exc, live.http_status))
                        if _broken(exc):
                            break
                    item = None
        except BaseException as exc:  # noqa: BLE001 - every waiting caller gets it
            err = friendly(conn, exc, live.http_status)
            if not isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
                log.warning("mcp: %s failed: %s", conn.id, err)
            pending = [item] if item else []
            while not live.queue.empty():
                pending.append(live.queue.get_nowait())
            for p in pending:
                if p and not p[2].done():
                    p[2].set_exception(err)
            if isinstance(exc, asyncio.CancelledError):
                raise
        finally:
            if self._live.get(conn.id) is live:
                self._live.pop(conn.id, None)
            while not live.queue.empty():                # (asked for after it was told to close: not lost)
                p = live.queue.get_nowait()
                if p and not p[2].done():
                    p[2].set_exception(ConnError(f"{conn.name}: the connection was closed meanwhile - try again."))

    @staticmethod
    async def _all_tools(client: Any) -> list[ToolInfo]:
        tools: list[ToolInfo] = []
        cursor = None
        for _ in range(20):
            page = await client.list_tools(cursor=cursor)
            tools += [_tool_info(t) for t in page.tools]
            cursor = page.next_cursor
            if not cursor:
                break
        return tools

    @asynccontextmanager
    async def _client(self, conn: Connection, inter: _Interactive | None, live: _Live) -> AsyncIterator[Any]:
        from mcp import Client
        from mcp.types import Implementation

        info = Implementation(name="pixel-cat", version=__version__)
        if conn.kind == "stdio":
            from mcp import StdioServerParameters, stdio_client

            if not conn.command.strip():
                raise ConnError(f"{conn.name} has no program to start.")
            env = self.secrets.env(conn.id)
            params = StdioServerParameters(command=conn.command, args=list(conn.args), env=env or None,
                                           cwd=conn.cwd or None, encoding_error_handler="replace")
            with open(log_path(conn.id), "w", encoding="utf-8", errors="replace") as errlog:
                async with asyncio.timeout(CONNECT_TIMEOUT) as tm:
                    async with Client(stdio_client(params, errlog=errlog), client_info=info,
                                      read_timeout_seconds=CALL_TIMEOUT) as client:
                        tm.reschedule(None)
                        yield client
            return
        from mcp.client.sse import sse_client
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import create_mcp_http_client

        headers = {"User-Agent": f"PixelCat/{__version__}"} | self.secrets.headers(conn.id)
        auth = None
        if conn.auth == "token":
            tok = self.secrets.token(conn.id)
            if not tok:
                raise NeedsToken(f"{conn.name} needs an access token (the chat's menu -> Connections).")
            headers["Authorization"] = f"Bearer {tok}"
        elif conn.auth == "oauth":
            auth = self._oauth(conn, inter)
        async def seen(resp: Any) -> None:
            if resp.status_code >= 400:
                live.http_status = resp.status_code

        timeout = SIGN_IN_TIMEOUT + CONNECT_TIMEOUT if inter else CONNECT_TIMEOUT
        if conn.url.rstrip("/").endswith("/sse"):
            transport = sse_client(conn.url, headers=headers, auth=auth)
            async with asyncio.timeout(timeout) as tm:
                async with Client(transport, client_info=info, read_timeout_seconds=CALL_TIMEOUT) as client:
                    tm.reschedule(None)
                    yield client
            return
        async with create_mcp_http_client(headers=headers, auth=auth) as http:
            http.event_hooks = {"request": [], "response": [seen]}
            async with asyncio.timeout(timeout) as tm:
                async with Client(streamable_http_client(conn.url, http_client=http), client_info=info,
                                  read_timeout_seconds=CALL_TIMEOUT) as client:
                    tm.reschedule(None)
                    yield client

    def _oauth(self, conn: Connection, inter: _Interactive | None) -> Any:
        from mcp.client.auth import OAuthClientProvider
        from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata

        redirect = inter.callback.redirect if inter else (self.secrets.oauth(conn.id).get("redirect")
                                                          or f"http://127.0.0.1:{CALLBACK_PORT}/callback")
        meta = OAuthClientMetadata(client_name="Pixel Cat", redirect_uris=[redirect],
                                   grant_types=["authorization_code", "refresh_token"], response_types=["code"],
                                   token_endpoint_auth_method="none")

        async def redirect_handler(url: str) -> None:
            if inter is None:
                raise NeedsSignIn(f"{conn.name} needs you to sign in (the chat's menu -> Connections -> "
                                  f"{conn.name} -> Sign in).")
            u = urlparse(url)
            if u.scheme != "https" and (u.hostname or "") not in ("localhost", "127.0.0.1"):
                raise ConnError(f"{conn.name}'s sign-in page isn't https - not opened.")
            log.info("mcp: %s - sign-in page opened in the browser (%s)", conn.id, u.netloc)
            inter.open_url(url)

        async def callback_handler() -> Any:
            assert inter is not None
            res = await asyncio.to_thread(inter.callback.wait, inter.cancel, SIGN_IN_TIMEOUT)
            return AuthorizationCodeResult(code=res["code"], state=res.get("state"), iss=res.get("iss"))

        return OAuthClientProvider(server_url=conn.url, client_metadata=meta,
                                   storage=_Store(self.secrets, conn.id, redirect),
                                   redirect_handler=redirect_handler, callback_handler=callback_handler)


def _broken(exc: BaseException) -> bool:
    """The connection itself is gone (not just one failed call)."""
    names = {type(e).__name__ for e in _leaves(exc)}
    return bool(names & {"ClosedResourceError", "BrokenResourceError", "EndOfStream", "ConnectError",
                         "RemoteProtocolError", "ReadError"})
