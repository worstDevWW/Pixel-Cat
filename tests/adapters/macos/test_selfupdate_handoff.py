"""The key hand-over and the code-signature helpers (fake Security, real Unix sockets)."""
from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest

from adapters.macos.fakes import FakeModule
from adapters.macos.sufakes import SHA1, FakeCode
from pixelcat.adapters.macos import _objc
from pixelcat.adapters.macos.selfupdate import codesig, handoff

KEY = bytes(range(32))
OWN = f'identifier "io.test.pixelcat" and certificate leaf = H"{SHA1}"'


class Store:
    def __init__(self, key: bytes | None = KEY) -> None:
        self.key, self.adopted = key, []

    def export_key(self) -> bytes | None:
        return self.key

    def adopt_key(self, key: bytes) -> None:
        self.adopted.append(key)


@pytest.fixture
def code() -> FakeCode:
    fake = FakeCode(OWN)
    fake.default_peer = codesig.Peer(True, Path("/Applications/Pixel Cat.app"))
    return fake


@pytest.fixture
def served(code: FakeCode):  # type: ignore[no-untyped-def]
    servers: list[handoff.Server] = []

    def start(store: Store | None = None, install: Path = Path("/Applications/Pixel Cat.app")):  # type: ignore[no-untyped-def]
        server, why = handoff.start_server(install, store or Store(), code)
        assert server is not None, why
        servers.append(server)
        return server
    yield start
    for server in servers:
        server.stop()


ROOTS = [Path("/Applications/Pixel Cat.app")]


def test_the_key_goes_to_a_verified_peer_and_is_adopted(code: FakeCode, served) -> None:  # type: ignore[no-untyped-def]
    server = served()
    new = Store(None)
    assert handoff.adopt(server.path, new, code, ROOTS) is None
    assert new.adopted == [KEY] and server.served == 1
    assert {req for _, req in code.peer_checks} == {OWN}                  # both sides check against the shared DR


def test_the_server_answers_only_after_the_hello(code: FakeCode, served) -> None:  # type: ignore[no-untyped-def]
    server = served()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(0.7)
        conn.connect(str(server.path))
        with pytest.raises(TimeoutError):               # the client is verified, but silent: nothing is sent
            conn.recv(10)
        assert server.served == 0
        conn.sendall(handoff.HELLO)
        conn.settimeout(5)
        data = b""
        while chunk := conn.recv(4096):                 # (the server ends its side after the answer)
            data += chunk
    assert b'"key"' in data and server.served == 1


def test_a_client_that_checks_nothing_first_still_gets_nothing_from_a_wrong_peer(code: FakeCode, served) -> None:  # type: ignore[no-untyped-def]
    server = served()
    code.default_peer = codesig.Peer(False, None, "not us")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(3)
        conn.connect(str(server.path))
        conn.sendall(handoff.HELLO)
        assert conn.recv(10) == b"" and server.served == 0


def test_the_socket_folder_is_private_and_short(served) -> None:  # type: ignore[no-untyped-def]
    server = served()
    assert len(os.fsencode(str(server.path))) < handoff.MAX_SOCKET_PATH
    assert (server.folder.stat().st_mode & 0o777) == 0o700 and (server.path.stat().st_mode & 0o777) == 0o600
    folder = server.folder
    server.stop()
    assert not folder.exists()


def test_a_peer_with_the_wrong_requirement_gets_nothing(code: FakeCode, served) -> None:  # type: ignore[no-untyped-def]
    server = served()
    code.default_peer = codesig.Peer(False, Path("/Applications/Pixel Cat.app"), "doesn't satisfy the requirement")
    new = Store(None)
    err = handoff.adopt(server.path, new, code, ROOTS)
    assert err and new.adopted == [] and server.served == 0


def test_a_peer_outside_the_install_path_gets_nothing(code: FakeCode, served) -> None:  # type: ignore[no-untyped-def]
    server = served()
    code.default_peer = codesig.Peer(True, Path("/Users/me/Downloads/Pixel Cat.app"))   # same DR, wrong place
    new = Store(None)
    assert handoff.adopt(server.path, new, code, ROOTS) is not None
    assert new.adopted == [] and server.served == 0


def test_the_client_checks_the_old_version_too(code: FakeCode, served) -> None:  # type: ignore[no-untyped-def]
    server = served()
    new = Store(None)
    err = handoff.adopt(server.path, new, code, [Path("/somewhere/else")])
    assert err and "unexpected place" in err and new.adopted == []


def test_an_adhoc_own_signature_never_serves_or_receives(code: FakeCode) -> None:
    code.own = 'cdhash H"abcd"'
    server, why = handoff.start_server(Path("/Applications/Pixel Cat.app"), Store(), code)
    assert server is None and "ad-hoc" in why
    assert "ad-hoc" in (handoff.adopt(Path("/x/h"), Store(None), code, ROOTS) or "")


def test_a_new_bundle_with_another_requirement_is_refused(code: FakeCode) -> None:
    code.bundles["/Applications/Pixel Cat.app"] = 'cdhash H"abcd"'          # an ad-hoc build: DR differs
    server, why = handoff.start_server(Path("/Applications/Pixel Cat.app"), Store(), code)
    assert server is None and "another designated requirement" in why


def test_an_invalid_new_bundle_is_refused(code: FakeCode) -> None:
    code.invalid.add("/Applications/Pixel Cat.app")
    server, why = handoff.start_server(Path("/Applications/Pixel Cat.app"), Store(), code)
    assert server is None and "integrity" in why
    assert code.checked == [("/Applications/Pixel Cat.app", OWN)]


def test_no_key_means_nothing_to_hand_over(code: FakeCode) -> None:
    server, why = handoff.start_server(Path("/Applications/Pixel Cat.app"), Store(None), code)
    assert server is None and "no data key" in why


def test_the_client_refuses_a_folder_that_isnt_private(code: FakeCode, served) -> None:  # type: ignore[no-untyped-def]
    server = served()
    os.chmod(server.folder, 0o755)
    assert "private" in (handoff.adopt(server.path, Store(None), code, ROOTS) or "")
    os.chmod(server.folder, 0o700)
    assert handoff.adopt(server.path, Store(None), code, ROOTS) is None


def test_the_client_refuses_a_folder_of_someone_else(code: FakeCode, served, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    server = served()
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(server.folder).st_uid + 1)
    assert "private" in (handoff.adopt(server.path, Store(None), code, ROOTS) or "")


def test_a_symlinked_folder_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(handoff.HandoffError):
        handoff.check_socket_dir(tmp_path / "link")


def test_no_server_at_all_is_just_a_failed_handoff(code: FakeCode, tmp_path: Path) -> None:
    folder = tmp_path / "pc"
    folder.mkdir(mode=0o700)
    err = handoff.adopt(folder / "h", Store(None), code, ROOTS)
    assert err and "can't connect" in err


def test_a_garbled_answer_is_refused(code: FakeCode, tmp_path: Path) -> None:
    folder = Path(handoff.new_socket_dir())
    path = folder / "h"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    srv.listen(1)
    import threading

    def answer() -> None:
        conn, _ = srv.accept()
        conn.sendall(b'{"v": 1, "key": "AAAA"}')
        conn.close()
    t = threading.Thread(target=answer)
    t.start()
    try:
        assert handoff.adopt(path, Store(None), code, ROOTS) is not None
    finally:
        t.join()
        srv.close()
        path.unlink()
        folder.rmdir()


# ------------------------------------------------------------------ codesig with a fake Security
class FakeSecurity:
    def __init__(self) -> None:
        self.status = 0
        self.flags: list[int] = []
        self.module = FakeModule(
            kSecCSStrictValidate=1, kSecCSCheckAllArchitectures=2, kSecCSCheckNestedCode=4,
            kSecGuestAttributeAudit="audit", SecCodeCopySelf=lambda f, o: (0, "self"),
            SecCodeCopyDesignatedRequirement=lambda code, f, o: (0, f"req-of-{code}"),
            SecRequirementCopyString=lambda req, f, o: (0, f'identifier "a" and {req}'),
            SecStaticCodeCreateWithPath=lambda url, f, o: (0, f"static:{url}"),
            SecRequirementCreateWithString=lambda text, f, o: (0, f"compiled:{text}"),
            SecStaticCodeCheckValidity=self.static_check, SecCodeCopyGuestWithAttributes=lambda *a: (0, "guest"),
            SecCodeCopyPath=lambda code, f, o: (0, FakeModule(path=lambda: "/Applications/Pixel Cat.app")),
            SecCodeCheckValidity=lambda code, f, req: self.status)
        self.foundation = FakeModule(NSURL=FakeModule(fileURLWithPath_=lambda p: p),
                                     NSData=FakeModule(dataWithBytes_length_=lambda b, n: b))

    def static_check(self, code: str, flags: int, req: str) -> int:
        self.flags.append(flags)
        return self.status


@pytest.fixture
def sec(monkeypatch: pytest.MonkeyPatch) -> FakeSecurity:
    fake = FakeSecurity()
    monkeypatch.setattr(_objc, "SEC", fake.module)
    monkeypatch.setattr(_objc, "FN", fake.foundation)
    return fake


def test_a_bundle_check_is_strict_for_all_architectures_and_nested_code(sec: FakeSecurity) -> None:
    assert codesig.CodeSigning().check_bundle(Path("/a/B.app"), "anchor apple").ok
    assert sec.flags == [1 | 2 | 4]


def test_an_invalid_bundle_fails_the_check_and_says_so(sec: FakeSecurity) -> None:
    sec.status = -67061
    check = codesig.CodeSigning().check_bundle(Path("/a/B.app"))
    assert not check.ok and "-67061" in check.reason


def test_own_and_bundle_requirements(sec: FakeSecurity) -> None:
    cs = codesig.CodeSigning()
    assert cs.own_requirement() == 'identifier "a" and req-of-self'
    assert cs.bundle_requirement(Path("/a/B.app")) == 'identifier "a" and req-of-static:/a/B.app'


def test_a_peer_is_a_guest_that_satisfies_the_requirement(sec: FakeSecurity) -> None:
    cs = codesig.CodeSigning()
    peer = cs.check_peer(b"t" * 32, "anchor apple")
    assert peer.ok and peer.path == Path("/Applications/Pixel Cat.app")
    sec.status = -67050
    assert not cs.check_peer(b"t" * 32, "anchor apple").ok
