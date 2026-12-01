"""Fakes for the self-update tests: the signing tools (security, openssl, codesign, xattr ...) as one ``_objc.run``,
the Security-framework answers (:class:`FakeCode`), and a secret store."""
from __future__ import annotations

import re
import subprocess
import json
import plistlib
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pixelcat.adapters.macos.selfupdate import codesig
from pixelcat.domain import KeyMissing

LOGIN = "/Users/test/Library/Keychains/login.keychain-db"
SHA1 = "AB" * 20
FINGERPRINT = "SHA1 Fingerprint=" + ":".join(["AB"] * 20)


class FakeTools:
    """``_objc.run`` for security / openssl / codesign / xattr / hdiutil / ditto / tccutil ...; every call is
    recorded in ``calls`` (argv), ``inputs`` (stdin) and ``envs``.  ``events`` is the ordered log of what happened."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.inputs: list[str | None] = []
        self.envs: list[dict[str, str] | None] = []
        self.events: list[str] = []
        self.search_list = [LOGIN]
        self.search_lists_at_sign: list[list[str]] = []
        self.identity_imported = False
        self.password: str | None = None
        self.locked = True
        self.script: list[str] = []
        self.fail: dict[str, int] = {}              # "codesign:Foo" / "security:unlock-keychain" ... -> rc / status
        self.xattrs = ""                            # what ``xattr -r`` prints
        self.signed: list[str] = []
        self.dr_leaf = SHA1
        self.dmgs: dict[Path, Path] = {}            # a dmg file -> the folder that is its content
        self.mounts: set[Path] = set()
        self.ps_output = ""
        self.on_tccutil: Callable[[], None] = lambda: None
        self.refuse_restore = False                 # a restore of the list doesn't take

    def __call__(self, argv: list[str], timeout: float, input: str | None = None,
                 env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        self.inputs.append(input)
        self.envs.append(env)
        tool = Path(argv[0]).name
        handler = getattr(self, "_" + tool, None)
        if handler is None:
            raise AssertionError(f"unexpected program {argv!r} (give FakeTools a _{tool})")
        res = handler(argv, input, env)
        return subprocess.CompletedProcess(argv, *res)

    # -- security
    def _security(self, argv: list[str], input: str | None, env: Any) -> tuple[int, str, str]:
        if argv[1] == "-i":
            out = ""
            for line in (input or "").splitlines():
                words = re.findall(r'"([^"]*)"|(\S+)', line)
                cmd = [a or b for a, b in words]
                self.script.append(" ".join(cmd))
                status = self.fail.get("security:" + cmd[0], 0)
                if status:
                    out += f"{cmd[0]}: returned {status}\n"
                    continue
                self.events.append("security " + cmd[0])
                if cmd[0] == "create-keychain":
                    self.password = cmd[cmd.index("-p") + 1]
                    Path(cmd[-1]).write_text("kc")
                elif cmd[0] == "unlock-keychain":
                    if cmd[cmd.index("-p") + 1] != self.password:
                        out += "unlock-keychain: returned -25293\n"
                    else:
                        self.locked = False
                elif cmd[0] == "import":
                    self.identity_imported = True
            return 0, "", out
        if argv[1] == "list-keychains":
            if "-s" in argv:
                wanted = argv[argv.index("-s") + 1:]
                if not (self.refuse_restore and len(wanted) < len(self.search_list)):
                    self.search_list = wanted
                self.events.append("list-keychains -s")
                return 0, "", ""
            return 0, "".join(f'    "{p}"\n' for p in self.search_list), ""
        if argv[1] == "find-identity":
            return 0, (f'  1) {SHA1} "x"\n' if self.identity_imported else ""), ""
        if argv[1] == "lock-keychain":
            self.locked = True
            self.events.append("lock-keychain")
            return 0, "", ""
        if argv[1] == "delete-keychain":
            Path(argv[2]).unlink(missing_ok=True)
            self.events.append("delete-keychain")
            return 0, "", ""
        raise AssertionError(f"unexpected security {argv!r}")

    # -- openssl
    def _openssl(self, argv: list[str], input: str | None, env: Any) -> tuple[int, str, str]:
        if argv[1] == "req":
            Path(argv[argv.index("-keyout") + 1]).write_text("key")
            Path(argv[argv.index("-out") + 1]).write_text("cert")
            return 0, "", ""
        if argv[1] == "pkcs12":
            Path(argv[argv.index("-out") + 1]).write_text("p12")
            return 0, "", ""
        if argv[1] == "x509":
            return 0, FINGERPRINT + "\n", ""
        raise AssertionError(f"unexpected openssl {argv!r}")

    # -- codesign / xattr
    def _codesign(self, argv: list[str], input: str | None, env: Any) -> tuple[int, str, str]:
        if "--verify" in argv:
            return self.fail.get("codesign:verify", 0), "", "invalid" if self.fail.get("codesign:verify") else ""
        target = argv[-1]
        self.signed.append(target)
        self.events.append("codesign " + Path(target).name)
        self.search_lists_at_sign.append(list(self.search_list))
        rc = self.fail.get("codesign:" + Path(target).name, 0)
        return rc, "", "boom" if rc else ""

    # -- disk images, copies, LaunchServices, processes
    def _hdiutil(self, argv: list[str], input: str | None, env: Any) -> tuple[int, str, str]:
        if argv[1] == "attach":
            mount, dmg = Path(argv[argv.index("-mountpoint") + 1]), Path(argv[-1])
            self.events.append("attach")
            shutil.copytree(self.dmgs[dmg], mount, symlinks=True, dirs_exist_ok=True)
            self.mounts.add(mount)
            return 0, "", ""
        self.events.append("detach")
        mount = Path(argv[-1])
        shutil.rmtree(mount, ignore_errors=True)
        self.mounts.discard(mount)
        return 0, "", ""

    def _ditto(self, argv: list[str], input: str | None, env: Any) -> tuple[int, str, str]:
        self.events.append("ditto")
        shutil.copytree(argv[1], argv[2], symlinks=True)
        return 0, "", ""

    def _lsregister(self, argv: list[str], input: str | None, env: Any) -> tuple[int, str, str]:
        self.events.append("lsregister -u " + Path(argv[-1]).name)
        rc = self.fail.get("lsregister", 0)
        return rc, "", "lsregister failed" if rc else ""

    def _tccutil(self, argv: list[str], input: str | None, env: Any) -> tuple[int, str, str]:
        self.events.append("tccutil " + " ".join(argv[1:]))
        self.on_tccutil()
        rc = self.fail.get("tccutil", 0)
        return rc, "", "tccutil failed" if rc else ""

    def _open(self, argv: list[str], input: str | None, env: Any) -> tuple[int, str, str]:
        self.events.append("open " + Path(argv[-1]).name)
        return 0, "", ""

    def _ps(self, argv: list[str], input: str | None, env: Any) -> tuple[int, str, str]:
        return 0, self.ps_output, ""

    def _xattr(self, argv: list[str], input: str | None, env: Any) -> tuple[int, str, str]:
        if argv[1] == "-r":
            return 0, self.xattrs, ""
        self.events.append("xattr " + " ".join(argv[1:-1]))
        return 0, "", ""


class FakeSealer:
    """The data-key store as the signer sees it."""

    def __init__(self, exists: bool = False) -> None:
        self.exists = exists
        self.missing = False

    def key_exists(self) -> bool:
        return self.exists

    def protect(self, data: bytes) -> bytes:
        return b"SEALED:" + data[::-1]

    def unprotect(self, blob: bytes) -> bytes:
        if self.missing:
            raise KeyMissing("no key")
        return blob.removeprefix(b"SEALED:")[::-1]


class FakeCode:
    """``codesig.CodeSigning`` with chosen answers."""

    def __init__(self, own: str | None = f'identifier "x" and certificate leaf = H"{SHA1}"') -> None:
        self.own = own
        self.staged: str | None = None
        self.bundles: dict[str, str | None] = {}       # path -> declared DR (default: ours)
        self.invalid: set[str] = set()                 # paths failing the static check
        self.peers: dict[bytes, codesig.Peer] = {}
        self.default_peer = codesig.Peer(False, None, "unknown peer")
        self.checked: list[tuple[str, str | None]] = []
        self.peer_checks: list[tuple[bytes, str]] = []

    def own_requirement(self) -> str | None:
        return self.own

    def bundle_requirement(self, path: Path) -> str | None:
        if str(path) in self.bundles:
            return self.bundles[str(path)]
        if self.staged is not None and "staging.noindex" in str(path):
            return self.staged                          # a staged copy that was signed with the local identity
        return self.own

    def check_bundle(self, path: Path, requirement: str | None = None) -> codesig.Check:
        self.checked.append((str(path), requirement))
        if str(path) in self.invalid:
            return codesig.Check(False, "the signature is invalid")
        return codesig.Check(True)

    def check_peer(self, token: bytes, requirement: str) -> codesig.Peer:
        self.peer_checks.append((token, requirement))
        return self.peers.get(token, self.default_peer)


class FakeStore:
    """The data-key store as the installer, the hand-over and the uninstall see it."""

    def __init__(self, key: bytes | None = bytes(range(32))) -> None:
        self.key = key
        self.adopted: list[bytes] = []
        self.deleted = 0
        self.read_hooks: Any = None
        self.exists = False

    def export_key(self) -> bytes | None:
        return self.key

    def adopt_key(self, key: bytes) -> None:
        self.adopted.append(key)
        self.key = key

    def delete_key(self) -> None:
        self.deleted += 1

    def key_exists(self) -> bool:
        return self.exists

    def set_read_hooks(self, hooks: Any) -> None:
        self.read_hooks = hooks

    def protect(self, data: bytes) -> bytes:
        return b"SEALED:" + data[::-1]

    def unprotect(self, blob: bytes) -> bytes:
        return blob.removeprefix(b"SEALED:")[::-1]


def make_bundle(path: Path, version: str, bundle_id: str = "io.test.pixelcat", marker: str = "") -> Path:
    """A tiny bundle: an Info.plist, a 'main executable' and a marker telling which build it is."""
    (path / "Contents" / "MacOS").mkdir(parents=True, exist_ok=True)
    (path / "Contents" / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": bundle_id, "CFBundleShortVersionString": version, "CFBundleExecutable": "PixelCat"}))
    (path / "Contents" / "MacOS" / "PixelCat").write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 12)
    (path / "Contents" / "marker").write_text(marker or version)
    return path


def marker(app: Path) -> str:
    return (app / "Contents" / "marker").read_text()


class FakeHost:
    """``install.Host``: records, never starts anything; a scripted "new process" writes health phases as the fake
    clock moves (``script``: (seconds after the open, phase)); ``alive_pids`` tells who lives."""

    PID = 4242

    def __init__(self, events: list[str]) -> None:
        from pixelcat.adapters.macos.selfupdate import install

        self.events = events
        self.host = install.Host(lambda: events.append("release_lock"), self._acquire)
        self.now = 0.0
        self.script: list[tuple[float, str]] = []
        self.health_file: Path | None = None
        self.version = ""
        self.alive_pids: set[int] = {self.PID}
        self.opened_at: float | None = None
        self.host.sleep = self.advance
        self.host.clock = lambda: self.now
        self.host.alive = lambda pid: pid in self.alive_pids
        self.host.kill_app = lambda app: events.append("kill " + app.name)
        self.host.open_app = self.open_app
        self.on_open: Callable[[Path], None] = lambda app: None
        self.opens: list[Path] = []
        self.open_error: Exception | None = None

    def _acquire(self) -> bool:
        self.events.append("acquire_lock")
        return True

    def open_app(self, app: Path) -> None:
        self.events.append("open " + app.name)
        self.opens.append(app)
        if self.open_error:
            raise self.open_error
        self.opened_at = self.now
        self.on_open(app)

    def advance(self, seconds: float) -> None:
        self.now += seconds
        if self.opened_at is None or self.health_file is None:
            return
        due = [item for item in self.script if self.opened_at + item[0] <= self.now]
        for item in due:
            self.script.remove(item)
            self.health_file.write_text(json.dumps({"version": self.version, "pid": self.PID,
                                                    "phase": item[1], "t": self.now}))
