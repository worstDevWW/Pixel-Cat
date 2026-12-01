"""SecretStore on macOS: a random per-user data key in the Keychain (service ``PIXELCAT_KEYCHAIN_SERVICE`` or
"PixelCat" + the build channel's suffix (" Dev") + instance, account "data-key-v1"), data sealed with it (``savecrypt.seal_keyed``):
``PXK1 | key id (8) | nonce (16) | ciphertext | tag (32)``.

* The key is 32 random bytes in one generic-password item of the login keychain, made on the first
  :meth:`MacSecretStore.protect` and kept in memory after the first read.  (Not the data-protection keychain:
  an unbundled Python lacks the entitlement for it, ``errSecMissingEntitlement``.)
* The key id (``SHA256(key)[:8]``) tells data made with another key (another Mac user's, or a key that was
  deleted and made anew) from changed data; both are ``Unreadable``.
* Any failure to read or make the key item (a locked keychain, denied access, any other Keychain error, an
  item there that isn't a Pixel Cat key) raises ``SecretStoreUnavailable``: the data may be fine, so keep it and
  don't overwrite it.  ``Unreadable`` is only for the data itself (changed, another key); a missing key item when
  reading is ``KeyMissing``.  Nothing is ever stored unprotected.
* Self-update (``selfupdate/handoff.py``): the running version hands the key to the next one (:meth:`export_key`),
  which re-writes the item with ``SecItemUpdate`` (:meth:`adopt_key`) - that makes it the item's partition owner, so
  reading it never asks for the login password; a rollback re-writes it again (:meth:`adopt_key` with the old key).
* ``PIXELCAT_TEST_KEYCHAIN`` (a keychain file) points every call at that keychain instead of the login keychain:
  for the headless end-to-end test only.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import threading
from collections.abc import Callable
from typing import Any

from ... import savecrypt
from ...domain import KeyMissing, SecretStoreUnavailable, Unreadable
from ...updates import buildinfo
from . import _objc

log = logging.getLogger(__name__)

ACCOUNT = "data-key-v1"
LABEL = "Pixel Cat data key"
MAGIC = b"PXK1"
KEY_LEN = 32
ID_LEN = 8
_MIN_BLOB = len(MAGIC) + ID_LEN + 16 + 32

# OSStatus codes (Security/SecBase.h)
OK = 0
NOT_FOUND = -25300                        # errSecItemNotFound
DUPLICATE = -25299                        # errSecDuplicateItem
# why the store can't be used right now (any other status says its OSStatus); the data may be fine
UNAVAILABLE = {
    -25308: "user interaction is not allowed (the keychain is locked)",   # errSecInteractionNotAllowed
    -25315: "user interaction is required but not allowed",               # errSecInteractionRequired
    -128: "access was denied",                                             # errSecUserCanceled
    -25293: "the keychain password was not accepted",                     # errSecAuthFailed
    -25291: "no keychain is available",                                    # errSecNotAvailable
    -25294: "the keychain could not be found",                             # errSecNoSuchKeychain
    -25307: "there is no default keychain",                                # errSecNoDefaultKeychain
}


def service() -> str:
    """The Keychain item's service name (tests use their own, never the real one)."""
    return os.environ.get("PIXELCAT_KEYCHAIN_SERVICE") or (
        "PixelCat" + buildinfo.app_suffix() + os.environ.get("PIXELCAT_INSTANCE", ""))


def key_id(key: bytes) -> bytes:
    return hashlib.sha256(key).digest()[:ID_LEN]


def _keys(key: bytes) -> tuple[bytes, bytes]:
    """The encryption and signing keys made from the data key."""
    return (hmac.new(key, b"pixelcat enc", hashlib.sha256).digest(),
            hmac.new(key, b"pixelcat mac", hashlib.sha256).digest())


def _error(status: int, doing: str) -> SecretStoreUnavailable:
    why = UNAVAILABLE.get(status, f"OSStatus {status}")
    return SecretStoreUnavailable(status, f"the Keychain can't be used right now ({doing}): {why}")


def _sec() -> Any:
    """pyobjc's Security module (or a test's fake)."""
    try:
        sec = _objc.SEC
        sec.kSecClass                     # imports it now: without pyobjc the store can't be used
    except ImportError as e:
        raise SecretStoreUnavailable(f"the Keychain can't be used: pyobjc's Security module is missing ({e})") from e
    return sec


def _test_keychain(sec: Any) -> Any | None:
    path = os.environ.get("PIXELCAT_TEST_KEYCHAIN")
    if not path:
        return None
    status, ref = sec.SecKeychainOpen(path.encode("utf-8"), None)
    if status != OK or ref is None:
        raise _error(status, "opening the test keychain")
    return ref


def _item(sec: Any, svc: str) -> dict[Any, Any]:
    """The item's query (and, for an add, its attributes)."""
    item = {sec.kSecClass: sec.kSecClassGenericPassword, sec.kSecAttrService: svc, sec.kSecAttrAccount: ACCOUNT}
    test = _test_keychain(sec)
    if test is not None:
        item[sec.kSecMatchSearchList] = [test]
    return item


def _read(svc: str) -> bytes | None:
    """The stored key, None if there is none."""
    sec = _sec()
    query = _item(sec, svc)
    query[sec.kSecReturnData] = True
    query[sec.kSecMatchLimit] = sec.kSecMatchLimitOne
    status, data = sec.SecItemCopyMatching(query, None)
    if status == NOT_FOUND:
        return None
    if status != OK:
        raise _error(status, "reading the data key")
    return bytes(data) if data is not None else b""


def _add(svc: str, key: bytes) -> int:
    sec = _sec()
    attrs = _item(sec, svc)
    attrs[sec.kSecAttrLabel] = LABEL
    attrs[sec.kSecValueData] = key
    test = _test_keychain(sec)
    if test is not None:
        attrs.pop(sec.kSecMatchSearchList, None)
        attrs[sec.kSecUseKeychain] = test
    status, _ = sec.SecItemAdd(attrs, None)
    return int(status)


def _update(svc: str, key: bytes) -> int:
    sec = _sec()
    return int(sec.SecItemUpdate(_item(sec, svc), {sec.kSecValueData: key}))


def _refuse_over_save() -> None:
    """A new key never goes next to a save that was made with the lost one: that would lock the save for good.
    (The core's "start fresh" moves the save files aside first, then a key may be made.)"""
    from ... import paths

    data = paths.data_dir()
    if any((data / name).exists() for name in ("save.dat", "save.bak")):
        raise SecretStoreUnavailable("the Keychain has no Pixel Cat key but a save exists: not making a new key "
                                     "(it would lock the save for good)")


class MacSecretStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: dict[str, bytes] = {}            # service -> data key
        # the self-update's health phases: called around the first read of the key (it may ask for a password)
        self._read_hooks: tuple[Callable[[], None], Callable[[], None]] | None = None

    def _key(self, create: bool) -> bytes:
        svc = service()
        with self._lock:
            key = self._cache.get(svc)
            if key is not None:
                return key
            hooks = self._read_hooks
            if hooks:
                hooks[0]()
            try:
                key = _read(svc)
            finally:
                if hooks:
                    hooks[1]()
            if key is None and create:
                _refuse_over_save()
                new = os.urandom(KEY_LEN)
                status = _add(svc, new)
                if status == OK:
                    key = new
                    log.info("made a new data key in the Keychain (service %s)", svc)
                elif status == DUPLICATE:             # another cat made it just now
                    key = _read(svc)
                    if key is None:
                        raise SecretStoreUnavailable(DUPLICATE, "the Keychain says the data key exists but "
                                                                "can't find it")
                else:
                    raise _error(status, "storing the data key")
            if key is None:
                raise KeyMissing("there is no Pixel Cat key in the Keychain: it was deleted, or this was made "
                                 "for another Mac user")
            if len(key) != KEY_LEN:                  # never overwritten: someone else's item, or damaged
                raise SecretStoreUnavailable(f"the Keychain item {svc!r} / {ACCOUNT!r} isn't a Pixel Cat data key")
            self._cache[svc] = key
            return key

    def protect(self, data: bytes) -> bytes:
        key = self._key(create=True)
        enc, mac = _keys(key)
        header = MAGIC + key_id(key)
        return header + savecrypt.seal_keyed(enc, mac, data, header)

    def unprotect(self, blob: bytes) -> bytes:
        if len(blob) < _MIN_BLOB or not blob.startswith(MAGIC):
            raise Unreadable("not protected by Pixel Cat on this Mac")
        header = blob[:len(MAGIC) + ID_LEN]
        key = self._key(create=False)
        if header[len(MAGIC):] != key_id(key):
            raise Unreadable("made with another key: for another Mac user, or before the key was made anew")
        enc, mac = _keys(key)
        return savecrypt.unseal_keyed(enc, mac, blob[len(header):], header)


# ------------------------------------------------------------------ self-update (functions: the SecretStore port
# has just protect and unprotect)
def key_exists(store: MacSecretStore) -> bool:
    """True if the key was already read or made in this run (never asks the Keychain)."""
    with store._lock:
        return service() in store._cache


def export_key(store: MacSecretStore) -> bytes | None:
    """The data key for the next version (this run's, else read: this version owns the item, so no prompt);
    None if there is none or it can't be read."""
    try:
        with store._lock:
            svc = service()
            key = store._cache.get(svc) or _read(svc)
    except (SecretStoreUnavailable, OSError):
        return None
    return key if key is not None and len(key) == KEY_LEN else None


def adopt_key(store: MacSecretStore, key: bytes) -> None:
    """Re-write the key item with ``key`` (``SecItemUpdate``; added if there is none): this version becomes its
    partition owner, so it reads the item without a password prompt.  Raises SecretStoreUnavailable."""
    if len(key) != KEY_LEN:
        raise SecretStoreUnavailable("the data key handed over has the wrong size")
    with store._lock:
        svc = service()
        status = _update(svc, key)
        if status == NOT_FOUND:
            status = _add(svc, key)
        if status != OK:
            raise _error(status, "re-writing the data key")
        store._cache[svc] = key


def delete_key(store: MacSecretStore) -> None:
    """Delete the key item (uninstall).  Raises SecretStoreUnavailable."""
    sec = _sec()
    with store._lock:
        svc = service()
        status = int(sec.SecItemDelete(_item(sec, svc)))
        if status not in (OK, NOT_FOUND):
            raise _error(status, "deleting the data key")
        store._cache.pop(svc, None)


def set_read_hooks(store: MacSecretStore, hooks: tuple[Callable[[], None], Callable[[], None]] | None) -> None:
    """Call ``hooks[0]`` before and ``hooks[1]`` after the first read of the key (the self-update's health phases:
    the read may ask for the login password)."""
    store._read_hooks = hooks
