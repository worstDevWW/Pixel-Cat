"""A fake MCP server for connections_test.py (developer tool) - never a real account.

    python tools/mcp_test_server.py stdio
    python tools/mcp_test_server.py http  <port> [<token>]   # Streamable HTTP at /mcp (Bearer <token> if given)
    python tools/mcp_test_server.py oauth <port>             # /mcp behind a fake OAuth sign-in (dynamic
                                                               client registration, PKCE, refresh)
Tools: add (read-only), make_note (writes into PIXELCAT_MCP_NOTES), wipe (destructive), picture (an
image), boom (fails), env_check (whether MCP_TEST_SECRET arrived - says yes/no, not the value).
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlencode

from mcp.server import MCPServer
from mcp.types import ImageContent, ToolAnnotations

PNG = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
srv = MCPServer("pixel-test", instructions="A test server. Use add for sums.")


@srv.tool(annotations=ToolAnnotations(read_only_hint=True))
def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b


@srv.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
def make_note(text: str) -> str:
    """Write a note (appends to the notes file)."""
    p = Path(os.environ.get("PIXELCAT_MCP_NOTES") or Path(tempfile.gettempdir()) / "pixelcat-mcp-notes.txt")
    with p.open("a", encoding="utf-8") as f:
        f.write(text + "\n")
    return f"noted ({len(text)} characters)"


@srv.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True))
def wipe(what: str) -> str:
    """Delete everything of a kind (pretend)."""
    return f"wiped {what} (pretend)"


@srv.tool()
def picture() -> list:
    """Return a tiny picture."""
    return [ImageContent(type="image", data=PNG, mime_type="image/png")]


@srv.tool()
def boom() -> str:
    """Always fails."""
    raise ValueError("the test tool failed on purpose")


@srv.tool()
def env_check() -> str:
    """Whether the secret environment value arrived."""
    return "secret: yes" if os.environ.get("MCP_TEST_SECRET") == "s3cret-value" else "secret: no"


def _guarded(app, port: int, token: str | None, oauth: bool):  # type: ignore[no-untyped-def]
    base = f"http://127.0.0.1:{port}"
    state = {"codes": {}, "clients": {}}

    async def respond(send, status: int, body: object, headers: list | None = None) -> None:  # type: ignore[no-untyped-def]
        data = json.dumps(body).encode() if not isinstance(body, bytes) else body
        hs = [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())] + (headers or [])
        await send({"type": "http.response.start", "status": status, "headers": hs})
        await send({"type": "http.response.body", "body": data})

    async def read_body(receive) -> bytes:  # type: ignore[no-untyped-def]
        body = b""
        while True:
            m = await receive()
            body += m.get("body", b"")
            if not m.get("more_body"):
                return body

    async def asgi(scope, receive, send):  # type: ignore[no-untyped-def]
        if scope["type"] != "http":
            return await app(scope, receive, send)
        path = scope["path"]
        if oauth and path.startswith("/.well-known/oauth-protected-resource"):
            return await respond(send, 200, {"resource": f"{base}/mcp", "authorization_servers": [base]})
        if oauth and path.startswith("/.well-known/oauth-authorization-server"):
            return await respond(send, 200, {
                "issuer": base, "authorization_endpoint": f"{base}/authorize", "token_endpoint": f"{base}/token",
                "registration_endpoint": f"{base}/register", "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"]})
        if oauth and path == "/register":
            meta = json.loads(await read_body(receive) or b"{}")
            cid = f"client-{len(state['clients']) + 1}"
            state["clients"][cid] = meta
            return await respond(send, 201, {**meta, "client_id": cid, "client_id_issued_at": 1})
        if oauth and path == "/authorize":
            q = {k: v[0] for k, v in parse_qs(scope["query_string"].decode()).items()}
            if q.get("client_id") not in state["clients"] or q.get("code_challenge_method") != "S256":
                return await respond(send, 400, {"error": "invalid_request"})
            state["codes"]["code-1"] = q
            loc = q["redirect_uri"] + "?" + urlencode({"code": "code-1", "state": q.get("state", "")})
            return await respond(send, 302, b"", [(b"location", loc.encode())])
        if oauth and path == "/token":
            form = {k: v[0] for k, v in parse_qs((await read_body(receive)).decode()).items()}
            if form.get("grant_type") == "refresh_token" and form.get("refresh_token") == "refresh-1":
                return await respond(send, 200, {"access_token": "token-2", "token_type": "Bearer", "expires_in": 3600,
                                                 "refresh_token": "refresh-1"})
            if form.get("grant_type") == "authorization_code" and form.get("code") in state["codes"] \
                    and form.get("code_verifier"):
                return await respond(send, 200, {"access_token": "token-1", "token_type": "Bearer", "expires_in": 3600,
                                                 "refresh_token": "refresh-1"})
            return await respond(send, 400, {"error": "invalid_grant"})
        if path.startswith("/mcp"):
            want = ("token-1", "token-2") if oauth else ((token,) if token else ())
            auth = dict(scope["headers"]).get(b"authorization", b"").decode()
            if want and auth not in [f"Bearer {w}" for w in want]:
                hdr = (f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource/mcp"'
                       if oauth else 'Bearer realm="test"')
                return await respond(send, 401, {"error": "unauthorized"}, [(b"www-authenticate", hdr.encode())])
        return await app(scope, receive, send)

    return asgi


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "stdio"
    if mode == "stdio":
        srv.run()
        return
    import uvicorn

    port = int(sys.argv[2])
    token = sys.argv[3] if len(sys.argv) > 3 else None
    app = _guarded(srv.streamable_http_app(host="127.0.0.1"), port, token, mode == "oauth")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
