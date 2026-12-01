"""Code signatures through Security.framework: our own designated requirement (DR), the static validity of a
bundle on disk, and the code of a connected peer process (by its audit token).

Every Security call goes through the ``_objc.SEC`` / ``_objc.FN`` proxies, so tests fake them.  A validity check
is "strict, all architectures, nested code" (:func:`strict_flags`): a changed, added or removed file in the bundle
fails it.  An ad-hoc DR (``cdhash H"..."``) names one build, so it is never accepted as the shared requirement.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import _objc

log = logging.getLogger(__name__)

_LEAF = re.compile(r'certificate leaf = H"([0-9A-Fa-f]{40})"')


@dataclass(frozen=True)
class Check:
    ok: bool
    reason: str = ""


@dataclass(frozen=True)
class Peer:
    ok: bool
    path: Path | None = None
    reason: str = ""


def is_adhoc(requirement: str | None) -> bool:
    """True for no requirement at all and for an ad-hoc signature's (``cdhash H"..."``)."""
    return requirement is None or requirement.lstrip().startswith("cdhash ")


def leaf_hash(requirement: str | None) -> str | None:
    """The SHA-1 of the signing certificate a DR is bound to (upper case), None for an ad-hoc DR."""
    match = _LEAF.search(requirement or "")
    return match.group(1).upper() if match else None


def strict_flags() -> int:
    sec = _objc.SEC
    return int(sec.kSecCSStrictValidate | sec.kSecCSCheckAllArchitectures | sec.kSecCSCheckNestedCode)


def _requirement_text(code: Any) -> str | None:
    sec = _objc.SEC
    status, req = sec.SecCodeCopyDesignatedRequirement(code, 0, None)
    if status != 0 or req is None:
        return None
    status, text = sec.SecRequirementCopyString(req, 0, None)
    return str(text) if status == 0 and text is not None else None


def _static(path: Path) -> Any | None:
    url = _objc.FN.NSURL.fileURLWithPath_(str(path))
    status, code = _objc.SEC.SecStaticCodeCreateWithPath(url, 0, None)
    return code if status == 0 else None


def _compile(requirement: str) -> Any | None:
    status, req = _objc.SEC.SecRequirementCreateWithString(requirement, 0, None)
    return req if status == 0 else None


class CodeSigning:
    def own_requirement(self) -> str | None:
        """The DR of this running process (None: unsigned, or Security says no)."""
        status, me = _objc.SEC.SecCodeCopySelf(0, None)
        return _requirement_text(me) if status == 0 and me is not None else None

    def bundle_requirement(self, path: Path) -> str | None:
        """The DR a bundle on disk declares."""
        code = _static(path)
        return _requirement_text(code) if code is not None else None

    def check_bundle(self, path: Path, requirement: str | None = None) -> Check:
        """Static validity of the bundle at ``path`` (strict, all architectures, nested code), and that it
        satisfies ``requirement`` if given (else its own)."""
        code = _static(path)
        if code is None:
            return Check(False, "the signature can't be read")
        if requirement is None:
            requirement = _requirement_text(code)
            if requirement is None:
                return Check(False, "it declares no designated requirement")
        req = _compile(requirement)
        if req is None:
            return Check(False, "the requirement is invalid")
        status = _objc.SEC.SecStaticCodeCheckValidity(code, strict_flags(), req)
        if status != 0:
            return Check(False, f"the signature is invalid (OSStatus {int(status)})")
        return Check(True)

    def check_peer(self, token: bytes, requirement: str) -> Peer:
        """The process with this audit token: a live guest that satisfies ``requirement`` (strict)."""
        sec = _objc.SEC
        data = _objc.FN.NSData.dataWithBytes_length_(token, len(token))
        status, code = sec.SecCodeCopyGuestWithAttributes(None, {sec.kSecGuestAttributeAudit: data}, 0, None)
        if status != 0 or code is None:
            return Peer(False, None, f"the peer's code can't be found (OSStatus {int(status)})")
        status, url = sec.SecCodeCopyPath(code, 0, None)
        path = Path(str(url.path())) if status == 0 and url is not None else None
        req = _compile(requirement)
        if req is None:
            return Peer(False, path, "the requirement is invalid")
        status = sec.SecCodeCheckValidity(code, sec.kSecCSStrictValidate, req)
        if status != 0:
            return Peer(False, path, f"the peer doesn't satisfy the requirement (OSStatus {int(status)})")
        return Peer(True, path)
