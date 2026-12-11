"""Pairing phones with this PC: its TLS certificate, the paired phones, their tokens, the one-time codes.

- The certificate (EC P-256, self-signed) is in %APPDATA%\\PixelCat\\phone\\cert.pem; its private key next to
  it, encrypted with a password that lives only in keys.dat (``phone:tls``).  The phone pins the
  certificate's SHA-256 (it comes in the pairing code), so nobody else can pose as this PC.
- A paired phone has an id and a token; keys.dat keeps only the token's SHA-256 (``phone:dev:<id>``), the
  save keeps its name (``SavedState.phones``).  Removing a phone deletes both - it can't connect any more.
- A pairing code is shown (as a QR code) only while the "Connect a phone" window is open, works once and
  for ten minutes at most - and the user still allows the phone on the PC before it's paired.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
import secrets
import socket
import ssl
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .. import paths

log = logging.getLogger(__name__)

CODE_TTL_S = 600
MAX_PHONES = 8
MAX_NAME = 40


def folder() -> Path:
    p = paths.data_dir() / "phone"
    p.mkdir(parents=True, exist_ok=True)
    return p


class Identity:
    """This PC's certificate for the phone link (made once)."""

    def __init__(self, creds: Any) -> None:
        self.creds = creds
        self._fp: str | None = None

    @property
    def cert_path(self) -> Path:
        return folder() / "cert.pem"

    @property
    def key_path(self) -> Path:
        return folder() / "key.pem"

    def ensure(self) -> None:
        pw = self.creds.get("phone:tls")
        if pw and self.cert_path.exists() and self.key_path.exists():
            return
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Pixel Cat")])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
                .not_valid_after(now + timedelta(days=365 * 25))
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .sign(key, hashes.SHA256()))
        pw = secrets.token_urlsafe(32)
        self.key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                    serialization.BestAvailableEncryption(pw.encode("ascii"))))
        self.cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        self.creds.set("phone:tls", pw)
        self._fp = None
        log.info("phone link: made this PC's certificate")

    @property
    def fingerprint(self) -> str:
        """SHA-256 of the certificate (DER), hex - what the phone pins."""
        if self._fp is None:
            self.ensure()
            der = ssl.PEM_cert_to_DER_cert(self.cert_path.read_text("ascii"))
            self._fp = hashlib.sha256(der).hexdigest()
        return self._fp

    def server_context(self) -> ssl.SSLContext:
        self.ensure()
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        pw = str(self.creds.get("phone:tls") or "")
        ctx.load_cert_chain(str(self.cert_path), str(self.key_path), password=lambda: pw.encode("ascii"))
        return ctx

    def reset(self) -> None:
        """A new certificate (every phone has to pair again)."""
        for p in (self.cert_path, self.key_path):
            p.unlink(missing_ok=True)
        self.creds.set("phone:tls", None)
        self._fp = None


@dataclass
class Phone:
    id: str
    name: str
    added: float
    last_seen: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "added": self.added, "last_seen": self.last_seen}

    @staticmethod
    def from_dict(d: Any) -> Phone | None:
        if not isinstance(d, dict) or not isinstance(d.get("id"), str) or not d["id"]:
            return None
        try:
            return Phone(d["id"], str(d.get("name") or "Phone")[:MAX_NAME], float(d.get("added") or 0),
                         float(d.get("last_seen") or 0))
        except (TypeError, ValueError):
            return None


def clean_name(name: Any) -> str:
    text = " ".join(str(name or "").split())
    text = "".join(ch for ch in text if ch.isprintable())
    return text[:MAX_NAME] or "Phone"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Phones:
    """The paired phones (``saved.phones``) and their tokens (keys.dat)."""

    def __init__(self, saved: Any, creds: Any) -> None:
        self.saved = saved
        self.creds = creds

    def all(self) -> list[Phone]:
        return [p for p in (Phone.from_dict(d) for d in self.saved.phones) if p is not None]

    def get(self, pid: str) -> Phone | None:
        return next((p for p in self.all() if p.id == pid), None)

    def add(self, name: str) -> tuple[Phone, str]:
        """A newly paired phone: (it, its token - given to the phone once, kept here only as a hash).  Kept for good
        only once the phone got its token (``trim`` then makes room) - else ``remove`` takes it back."""
        phone = Phone(secrets.token_hex(8), clean_name(name), time.time(), time.time())
        token = secrets.token_urlsafe(32)
        self.creds.set(f"phone:dev:{phone.id}", _token_hash(token))
        self.saved.phones = [p.to_dict() for p in self.all()] + [phone.to_dict()]
        return phone, token

    def trim(self, keep: str) -> None:
        """At most MAX_PHONES: the ones not seen the longest go (never ``keep``, the one just paired)."""
        phones = [p for p in self.all() if p.id != keep]
        while len(phones) + 1 > MAX_PHONES:
            oldest = min(phones, key=lambda p: p.last_seen or p.added)
            self.remove(oldest.id)
            phones.remove(oldest)

    def remove(self, pid: str) -> None:
        self.creds.set(f"phone:dev:{pid}", None)
        self.saved.phones = [d for d in self.saved.phones if not (isinstance(d, dict) and d.get("id") == pid)]

    def check(self, pid: Any, token: Any) -> Phone | None:
        """(Any thread.)  The phone if its token is right."""
        if not isinstance(pid, str) or not isinstance(token, str) or not pid or len(token) > 200:
            return None
        want = self.creds.get(f"phone:dev:{pid}")
        if not isinstance(want, str) or not hmac.compare_digest(want, _token_hash(token)):
            return None
        return self.get(pid)

    def seen(self, pid: str) -> None:
        for d in self.saved.phones:
            if isinstance(d, dict) and d.get("id") == pid:
                d["last_seen"] = time.time()


class PairingCode:
    """The one-time code in the QR code (only while the "Connect a phone" window is open)."""

    def __init__(self) -> None:
        self.code: str | None = None
        self.until = 0.0

    def new(self) -> str:
        self.code = secrets.token_urlsafe(12)
        self.until = time.monotonic() + CODE_TTL_S
        return self.code

    def clear(self) -> None:
        self.code = None

    @property
    def valid(self) -> bool:
        return self.code is not None and time.monotonic() < self.until

    def matches(self, code: Any) -> bool:
        return (self.valid and isinstance(code, str) and self.code is not None
                and hmac.compare_digest(code.encode("utf-8"), self.code.encode("utf-8")))


def local_addresses() -> list[str]:
    """This PC's IPv4 addresses a phone on the same network can try - the one with the default route
    first.  ``PIXELCAT_PHONE_HOSTS`` (comma separated) replaces them (tests: the emulator's 10.0.2.2)."""
    env = os.environ.get("PIXELCAT_PHONE_HOSTS")
    if env:
        return [h.strip() for h in env.split(",") if h.strip()]
    out: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))                  # (no packet is sent - it only picks the route)
            out.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = str(info[4][0])
            if ip not in out:
                out.append(ip)
    except OSError:
        pass
    good = []
    for ip in out:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if a.is_loopback or a.is_link_local or a.is_unspecified:
            continue
        good.append(ip)
    return good[:4]


def pair_uri(pc_id: str, pc_name: str, hosts: list[str], port: int, fingerprint: str, code: str) -> str:
    q = {"v": "1", "id": pc_id, "n": pc_name, "h": ",".join(hosts), "p": str(port), "f": fingerprint, "c": code}
    return "pixelcat://pair?" + "&".join(f"{k}={quote(v, safe=',')}" for k, v in q.items())


def pc_name() -> str:
    return clean_name(os.environ.get("COMPUTERNAME") or socket.gethostname() or "PC")
