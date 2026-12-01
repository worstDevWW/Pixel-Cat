"""The app's own code-signing identity, and signing a bundle with it.

A self-signed certificate lives in a keychain of its own (``<data>/signing/local-signing.keychain-db``, never the
login keychain, no trust settings).  It is made once and **never** recreated automatically: a new certificate
changes the designated requirement and breaks every Keychain item and permission bound to it (an identity that
exists but can't be used raises :class:`IdentityUnusable`; updates stay off).

``/usr/bin/codesign`` only finds an identity in a keychain on the user's search list, so signing runs inside a
short window: save the list, append the signing keychain, sign, restore the list in ``finally``; the keychain is
locked again right after signing.  A crash inside the window is repaired at the next start
(:meth:`Signer.repair_search_list`).  No hardened runtime (self-signed it would need library validation off), no
timestamp.  Passwords never go through argv: ``security -i`` reads its commands from stdin, ``openssl`` reads
``env:``.  The keychain's password is a plain 0600 file in the 0700 signing folder until the data key exists,
then it is sealed with it (:meth:`Signer.seal_password`) and the plain file deleted.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import plistlib
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .. import _objc
from ....domain import SecretStoreUnavailable, Unreadable
from . import codesig

log = logging.getLogger(__name__)

SECURITY = "/usr/bin/security"
OPENSSL = "/usr/bin/openssl"
CODESIGN = "/usr/bin/codesign"
XATTR = "/usr/bin/xattr"
KEYCHAIN_NAME = "local-signing.keychain-db"
PASSWORD_FILE = "keychain-password"
SEALED_FILE = "keychain-password.sealed"
META_FILE = "identity.json"
TIMEOUT = 60
SIGN_TIMEOUT = 300

_MACHO = {b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe"}
_FAT = {b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf", b"\xbe\xba\xfe\xca", b"\xbf\xba\xfe\xca"}
_BUNDLES = (".framework", ".app", ".bundle", ".xpc", ".appex", ".plugin")
_DETRITUS = ("com.apple.FinderInfo", "com.apple.ResourceFork")
_SECURITY_ERROR = re.compile(r"^(\S+): returned (-?\d+)\s*$", re.M)

_CNF = """\
[ req ]
distinguished_name = dn
prompt = no
x509_extensions = codesign_ext

[ dn ]
CN = {cn}

[ codesign_ext ]
basicConstraints = critical,CA:false
keyUsage = critical,digitalSignature
extendedKeyUsage = critical,codeSigning
subjectKeyIdentifier = hash
"""


class SigningError(RuntimeError):
    """Signing (or making the identity) failed; the message says why."""


class IdentityUnusable(SigningError):
    """The local identity exists but can't be used (deleted, locked for good, password lost).  Never recreated."""


class Sealer(Protocol):
    """The data-key store (``MacSecretStore``): seals the signing keychain's password once the key exists."""

    def protect(self, data: bytes) -> bytes: ...
    def unprotect(self, blob: bytes) -> bytes: ...
    def key_exists(self) -> bool: ...


@dataclass(frozen=True)
class Identity:
    sha1: str
    keychain: Path
    created: bool


def common_name(dev: bool) -> str:
    return "Pixel Cat Dev Local Signing" if dev else "Pixel Cat Local Signing"


def is_macho(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            head = f.read(8)
    except OSError:
        return False
    if head[:4] in _MACHO:
        return True
    if head[:4] in _FAT and len(head) == 8:       # (a Java class file has the same magic, then a version >= 45)
        n = int.from_bytes(head[4:8], "big" if head[:4] in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf") else "little")
        return 0 < n < 30
    return False


def _quote(arg: str) -> str:
    if any(c in arg for c in '"\\\n\r'):
        raise SigningError("a character that can't be passed to security")
    return f'"{arg}"'


class Signer:
    def __init__(self, signing_dir: Path, cn: str, sealer: Sealer | None = None,
                 code: codesig.CodeSigning | None = None) -> None:
        self.dir = Path(signing_dir)
        self.cn = cn
        self.sealer = sealer
        self.code = code or codesig.CodeSigning()
        self.keychain = self.dir / KEYCHAIN_NAME

    # ------------------------------------------------------------------ programs
    def _run(self, argv: list[str], timeout: float = TIMEOUT, input: str | None = None,
             env: dict[str, str] | None = None) -> tuple[int, str]:
        try:
            res = _objc.run(argv, timeout=timeout, input=input, env=env)
        except OSError as exc:
            return -1, str(exc)
        except subprocess.TimeoutExpired as exc:
            return -999, f"{argv[0]} didn't answer in {timeout} s: {exc}"
        return res.returncode, ((res.stdout or "") + (res.stderr or "")).strip()

    def _security(self, *commands: list[str]) -> None:
        """Run ``security`` commands through ``security -i`` (secrets on stdin, not in argv).  Raises
        SigningError if one fails (``-i`` always exits 0; it prints ``<command>: returned <status>``)."""
        script = "".join(" ".join(_quote(a) for a in cmd) + "\n" for cmd in commands)
        rc, out = self._run([SECURITY, "-i"], input=script)
        failed = _SECURITY_ERROR.findall(out)
        if rc != 0 or failed:
            name, status = failed[0] if failed else (commands[0][0], str(rc))
            raise SigningError(f"security {name} failed ({status})")

    # ------------------------------------------------------------------ the keychain search list
    def search_list(self) -> list[str]:
        rc, out = self._run([SECURITY, "list-keychains", "-d", "user"])
        return [ln.strip().strip('"') for ln in out.splitlines() if ln.strip()] if rc == 0 else []

    def _set_search_list(self, paths: list[str]) -> None:
        if not paths:
            raise SigningError("refusing to set an empty keychain search list")
        rc, out = self._run([SECURITY, "list-keychains", "-d", "user", "-s", *paths])
        if rc != 0:
            raise SigningError(f"list-keychains -s failed: {out[-200:]}")

    def _restore_search_list(self, saved: list[str], expected_change: bool = True) -> None:
        if self.search_list() == saved:
            return
        if not expected_change:
            log.warning("the keychain search list changed - restoring it")
        self._set_search_list(saved)
        if self.search_list() != saved:
            raise SigningError("couldn't restore the keychain search list")

    @contextlib.contextmanager
    def search_list_window(self) -> Iterator[None]:
        saved = self.search_list()
        if not saved:
            raise SigningError("refusing to change an empty keychain search list")
        if os.path.realpath(self.keychain) in {os.path.realpath(p) for p in saved}:
            yield
            return
        try:
            self._set_search_list([*saved, str(self.keychain)])
            yield
        finally:
            self._restore_search_list(saved)

    def repair_search_list(self) -> bool:
        """Crash recovery: drop the signing keychain from the search list if a window never closed.
        True if it had to."""
        saved = self.search_list()
        target = os.path.realpath(self.keychain)
        cleaned = [p for p in saved if os.path.realpath(p) != target]
        if cleaned == saved or not cleaned:
            return False
        self._restore_search_list(cleaned, expected_change=False)
        return True

    # ------------------------------------------------------------------ the identity
    @property
    def _meta_file(self) -> Path:
        return self.dir / META_FILE

    def metadata(self) -> dict | None:
        try:
            data = json.loads(self._meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and isinstance(data.get("sha1"), str) else None

    def sha1(self) -> str | None:
        meta = self.metadata()
        return meta["sha1"].upper() if meta else None

    def is_local(self, requirement: str | None) -> bool:
        """True if a DR is bound to our identity's certificate."""
        mine = self.sha1()
        return mine is not None and codesig.leaf_hash(requirement) == mine

    def password(self) -> str:
        sealed, plain = self.dir / SEALED_FILE, self.dir / PASSWORD_FILE
        if sealed.is_file():
            if self.sealer is None:
                raise SigningError("the signing password is sealed and there is no data key to open it")
            try:
                return self.sealer.unprotect(sealed.read_bytes()).decode("utf-8")
            except Unreadable as exc:
                raise IdentityUnusable(f"the signing keychain's password can't be opened any more: {exc}") from exc
            except (SecretStoreUnavailable, OSError, UnicodeDecodeError) as exc:
                raise SigningError(f"the signing keychain's password can't be read now: {exc}") from exc
        try:
            text = plain.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if not text:
            raise IdentityUnusable("the signing keychain's password is gone")
        return text

    def seal_password(self) -> bool:
        """Once the data key exists: seal the plain password with it and delete the plain file."""
        plain = self.dir / PASSWORD_FILE
        if not plain.is_file() or self.sealer is None:
            return False
        try:
            if not self.sealer.key_exists():
                return False
            pw = plain.read_text(encoding="utf-8").strip()
            blob = self.sealer.protect(pw.encode("utf-8"))
            if self.sealer.unprotect(blob).decode("utf-8") != pw:
                return False
            _write_private(self.dir / SEALED_FILE, blob)
            plain.unlink()
        except (SecretStoreUnavailable, Unreadable, OSError, UnicodeDecodeError):
            log.warning("couldn't seal the signing keychain's password", exc_info=True)
            return False
        return True

    def _unlock(self, pw: str) -> None:
        self._security(["unlock-keychain", "-p", pw, str(self.keychain)])

    def _lock(self) -> None:
        if self.keychain.exists():
            self._run([SECURITY, "lock-keychain", str(self.keychain)])

    def _has_identity(self, sha1: str) -> bool:
        rc, out = self._run([SECURITY, "find-identity", "-p", "codesigning", str(self.keychain)])
        return rc == 0 and sha1.upper() in out.upper()

    def ensure_identity(self) -> Identity:
        """The identity, made once.  Raises IdentityUnusable if one was made but can't be used now."""
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        meta = self.metadata()
        if meta is not None:
            if not self.keychain.exists():
                raise IdentityUnusable("the signing keychain was deleted")
            try:
                self._unlock(self.password())
                if not self._has_identity(meta["sha1"]):
                    raise IdentityUnusable("the signing identity is missing from its keychain")
            finally:
                self._lock()
            return Identity(meta["sha1"].upper(), self.keychain, False)
        if self.keychain.exists():                  # a first attempt that never finished: nothing was signed
            self.remove_keychain()
        return self._create()

    def _create(self) -> Identity:
        kc_pw, p12_pw = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        saved = self.search_list()
        if not saved:
            raise SigningError("refusing to change an empty keychain search list")
        work = Path(tempfile.mkdtemp(prefix="newid-", dir=self.dir))
        try:
            os.chmod(work, 0o700)
            _write_private(self.dir / PASSWORD_FILE, kc_pw.encode("utf-8"))
            self._security(["create-keychain", "-p", kc_pw, str(self.keychain)])
            self._restore_search_list(saved)
            os.chmod(self.keychain, 0o600)
            self._security(["set-keychain-settings", str(self.keychain)])   # never auto-locks (we lock it)
            self._unlock(kc_pw)
            cnf, key, crt, p12 = work / "openssl.cnf", work / "key.pem", work / "cert.pem", work / "id.p12"
            cnf.write_text(_CNF.format(cn=self.cn), encoding="utf-8")
            rc, out = self._run([OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", "3650",
                                 "-config", str(cnf), "-keyout", str(key), "-out", str(crt)])
            if rc != 0:
                raise SigningError(f"openssl req failed: {out[-200:]}")
            os.chmod(key, 0o600)
            rc, out = self._run([OPENSSL, "pkcs12", "-export", "-inkey", str(key), "-in", str(crt), "-name", self.cn,
                                 "-out", str(p12), "-passout", "env:PIXELCAT_P12PW"], env={"PIXELCAT_P12PW": p12_pw})
            if rc != 0:
                raise SigningError(f"openssl pkcs12 failed: {out[-200:]}")
            self._security(["import", str(p12), "-k", str(self.keychain), "-P", p12_pw, "-T", CODESIGN,
                            "-f", "pkcs12"])
            self._security(["set-key-partition-list", "-S", "apple-tool:,apple:", "-s", "-k", kc_pw,
                            str(self.keychain)])
            rc, out = self._run([OPENSSL, "x509", "-noout", "-fingerprint", "-sha1", "-in", str(crt)])
            match = re.search(r"=([0-9A-Fa-f:]{59})", out)
            if rc != 0 or not match:
                raise SigningError("couldn't read the certificate's fingerprint")
            sha1 = match.group(1).replace(":", "").upper()
            if not self._has_identity(sha1):
                raise SigningError("the identity isn't in its keychain after the import")
            _write_private(self._meta_file, json.dumps({"sha1": sha1, "cn": self.cn, "created": time.time()}).encode())
        except BaseException:
            with contextlib.suppress(SigningError):
                self._restore_search_list(saved)
            raise
        finally:
            shutil.rmtree(work, ignore_errors=True)
            self._lock()
        return Identity(sha1, self.keychain, True)

    def remove_keychain(self) -> None:
        """Delete the signing keychain (and what belongs to it); the identity metadata goes with it."""
        if self.keychain.exists():
            self._run([SECURITY, "delete-keychain", str(self.keychain)])
            with contextlib.suppress(OSError):
                self.keychain.unlink()
        for name in (META_FILE, PASSWORD_FILE, SEALED_FILE):
            with contextlib.suppress(OSError):
                (self.dir / name).unlink()

    # ------------------------------------------------------------------ signing
    @staticmethod
    def _main_executable(app: Path) -> Path | None:
        try:
            with open(app / "Contents" / "Info.plist", "rb") as f:
                name = plistlib.load(f).get("CFBundleExecutable")
        except (OSError, plistlib.InvalidFileException):
            return None
        return app / "Contents" / "MacOS" / name if isinstance(name, str) and name else None

    @staticmethod
    def signables(app: Path) -> tuple[list[Path], list[Path]]:
        """(Mach-O files except the main executable, nested bundles), each deepest first: the signing order."""
        main = Signer._main_executable(app)
        machos: list[Path] = []
        bundles: list[Path] = []
        for root, dirs, files in os.walk(app):
            here = Path(root)
            bundles += [here / d for d in dirs if d.endswith(_BUNDLES) and not (here / d).is_symlink()]
            for name in files:
                path = here / name
                if not path.is_symlink() and path != main and path.is_file() and is_macho(path):
                    machos.append(path)
        key: Callable[[Path], tuple[int, str]] = lambda p: (-len(p.parts), str(p))  # noqa: E731
        return sorted(machos, key=key), sorted(bundles, key=key)

    @staticmethod
    def _framework_target(framework: Path) -> Path:
        """A versioned framework is signed at its real version folder."""
        versions = framework / "Versions"
        if versions.is_dir() and not versions.is_symlink():
            current = versions / "Current"
            if current.is_symlink() and (versions / os.readlink(current)).is_dir():
                return versions / os.readlink(current)
            real = [v for v in versions.iterdir() if v.is_dir() and not v.is_symlink()]
            if len(real) == 1:
                return real[0]
        return framework

    def clear_detritus(self, app: Path) -> None:
        """codesign refuses a bundle with Finder info or resource forks ("detritus"): clear them if any."""
        rc, out = self._run([XATTR, "-r", str(app)], timeout=SIGN_TIMEOUT)
        if rc == 0 and any(name in out for name in _DETRITUS):
            self._run([XATTR, "-cr", str(app)], timeout=SIGN_TIMEOUT)

    def sign_bundle(self, app: Path, progress: Callable[[str], None] | None = None) -> Identity:
        """Sign every Mach-O file, nested bundle and the app (inside out) with the local identity.  Raises
        SigningError / IdentityUnusable; the search list is always back as it was."""
        identity = self.ensure_identity()
        self.clear_detritus(app)
        machos, bundles = self.signables(app)
        base = [CODESIGN, "--force", "--sign", identity.sha1, "--keychain", str(identity.keychain),
                "--timestamp=none"]
        targets = [*machos, *(self._framework_target(b) if b.suffix == ".framework" else b for b in bundles), app]
        try:
            self._unlock(self.password())
            with self.search_list_window():
                for n, target in enumerate(targets, 1):
                    if progress is not None and n % 10 == 1:
                        progress(f"Signing ({n} of {len(targets)}) …")
                    rc, out = self._run([*base, str(target)], timeout=SIGN_TIMEOUT)
                    if rc != 0:
                        raise SigningError(f"codesign failed for {target.name}: {out[-300:]}")
        finally:
            self._lock()
        return identity

    def verify_bundle(self, app: Path, sha1: str | None = None) -> codesig.Check:
        """``codesign --verify --deep --strict`` and the DR is bound to our certificate."""
        rc, out = self._run([CODESIGN, "--verify", "--deep", "--strict", str(app)], timeout=SIGN_TIMEOUT)
        if rc != 0:
            return codesig.Check(False, f"codesign: {out[-300:]}")
        want = (sha1 or self.sha1() or "").upper()
        if not want or codesig.leaf_hash(self.code.bundle_requirement(app)) != want:
            return codesig.Check(False, "the bundle isn't signed with the local identity")
        return codesig.Check(True)


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.chmod(path, 0o600)
