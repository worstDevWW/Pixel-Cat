"""The Keychain secret store: a data key in a generic-password item, data sealed with it (fake Security)."""
from __future__ import annotations

import os
import threading
import uuid
from typing import Any

import pytest

from adapters.macos.fakes import FakeModule
from pixelcat.adapters.macos import _objc, keychain
from pixelcat.domain import SecretStoreUnavailable, Unreadable

ITEM_KEYS = ("class", "service", "account")


class FakeKeychain:
    """A dict-backed Security module: generic-password items by (service, account)."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}
        self.read_status: int | None = None       # answer every read with this OSStatus
        self.add_status: int | None = None
        self.before_add: Any = None                # runs first in SecItemAdd (another cat adding its key)
        self.module = FakeModule(
            kSecClass="class", kSecClassGenericPassword="genp", kSecAttrService="service",
            kSecAttrAccount="account", kSecAttrLabel="label", kSecValueData="data", kSecReturnData="return-data",
            kSecMatchLimit="limit", kSecMatchLimitOne="one",
            SecItemCopyMatching=self.copy_matching, SecItemAdd=self.add, SecItemUpdate=self.update,
            SecItemDelete=self.delete, kSecMatchSearchList="search-list", kSecUseKeychain="use-keychain",
            SecKeychainOpen=lambda path, out: (0, f"keychain:{path.decode()}"))
        self.update_status: int | None = None

    def copy_matching(self, query: dict[str, Any], result: None) -> tuple[int, Any]:
        assert query["class"] == "genp" and query["return-data"] is True and query["limit"] == "one"
        if self.read_status is not None:
            return self.read_status, None
        item = self.items.get((query["service"], query["account"]))
        return (0, item["data"]) if item else (keychain.NOT_FOUND, None)

    def add(self, attrs: dict[str, Any], result: None) -> tuple[int, None]:
        if self.before_add:
            self.before_add()
        if self.add_status is not None:
            return self.add_status, None
        key = (attrs["service"], attrs["account"])
        if key in self.items:
            return keychain.DUPLICATE, None
        self.items[key] = dict(attrs)
        return 0, None

    def update(self, query: dict[str, Any], attrs: dict[str, Any]) -> int:
        if self.update_status is not None:
            return self.update_status
        item = self.items.get((query["service"], query["account"]))
        if item is None:
            return keychain.NOT_FOUND
        item["data"] = attrs["data"]
        return 0

    def delete(self, query: dict[str, Any]) -> int:
        return 0 if self.items.pop((query["service"], query["account"]), None) else keychain.NOT_FOUND

    def key(self, service: str = "PixelCat-tests-never") -> bytes:
        return self.items[(service, keychain.ACCOUNT)]["data"]


@pytest.fixture
def kc(monkeypatch: pytest.MonkeyPatch) -> FakeKeychain:
    fake = FakeKeychain()
    monkeypatch.setattr(_objc, "SEC", fake.module)
    return fake


def test_round_trip_makes_one_key_item_once(kc: FakeKeychain) -> None:
    store = keychain.MacSecretStore()
    blob = store.protect(b"the cat pass")
    assert blob.startswith(b"PXK1" + keychain.key_id(kc.key()))
    assert b"the cat pass" not in blob
    assert store.unprotect(blob) == b"the cat pass"
    item = kc.items[("PixelCat-tests-never", "data-key-v1")]
    assert item["label"] == "Pixel Cat data key" and item["class"] == "genp" and len(item["data"]) == 32
    store.protect(b"again")
    assert len(kc.module.called("SecItemAdd")) == 1
    assert len(kc.module.called("SecItemCopyMatching")) == 1           # then the key comes from memory
    assert keychain.MacSecretStore().unprotect(blob) == b"the cat pass"   # a new run reads the same key


def test_big_data_is_fine(kc: FakeKeychain) -> None:
    data = os.urandom(9_000_000)                                       # above the 8 MB export cap
    store = keychain.MacSecretStore()
    assert store.unprotect(store.protect(data)) == data


@pytest.mark.parametrize("change", [
    lambda b: b[:-1] + bytes([b[-1] ^ 1]),                             # the tag
    lambda b: b[:40] + bytes([b[40] ^ 1]) + b[41:],                    # the ciphertext
    lambda b: b"PXK2" + b[4:],                                         # the header
    lambda b: b[:30],                                                  # cut short
    lambda b: b"",
])
def test_a_changed_blob_is_unreadable(kc: FakeKeychain, change: Any) -> None:
    store = keychain.MacSecretStore()
    blob = store.protect(b"x" * 100)
    with pytest.raises(Unreadable):
        store.unprotect(change(blob))


def test_another_users_key_is_unreadable(kc: FakeKeychain, monkeypatch: pytest.MonkeyPatch) -> None:
    blob = keychain.MacSecretStore().protect(b"mine")
    kc.items.clear()
    other = keychain.MacSecretStore().protect(b"theirs")               # a new key: another user / key made anew
    assert keychain.MacSecretStore().unprotect(other) == b"theirs"
    with pytest.raises(Unreadable, match="another key"):
        keychain.MacSecretStore().unprotect(blob)


def test_a_missing_key_is_unreadable_and_not_made(kc: FakeKeychain) -> None:
    blob = keychain.MacSecretStore().protect(b"mine")
    kc.items.clear()
    with pytest.raises(Unreadable):
        keychain.MacSecretStore().unprotect(blob)
    assert kc.items == {} and len(kc.module.called("SecItemAdd")) == 1


def test_no_new_key_is_made_next_to_a_save(kc: FakeKeychain) -> None:
    from pixelcat import paths

    store = keychain.MacSecretStore()
    store.protect(b"first")
    kc.items.clear()                                   # the Keychain item was deleted
    (paths.data_dir() / "save.bak").write_bytes(b"made with the lost key")
    with pytest.raises(SecretStoreUnavailable, match="save exists"):
        keychain.MacSecretStore().protect(b"second")
    assert kc.items == {}
    (paths.data_dir() / "save.bak").unlink()           # "start fresh" moved the save aside
    keychain.MacSecretStore().protect(b"third")
    assert len(kc.items) == 1


def test_a_windows_save_never_asks_the_keychain(kc: FakeKeychain) -> None:
    with pytest.raises(Unreadable):
        keychain.MacSecretStore().unprotect(b"\x01\x00\x00\x00" + os.urandom(200))
    assert kc.module.calls == []


@pytest.mark.parametrize("status", [-25308, -128, -25293, -25315, -25291])
def test_a_locked_keychain_is_unavailable_not_unreadable(kc: FakeKeychain, status: int) -> None:
    blob = keychain.MacSecretStore().protect(b"mine")
    kc.read_status = status
    store = keychain.MacSecretStore()
    with pytest.raises(SecretStoreUnavailable) as e:
        store.unprotect(blob)
    assert e.value.errno == status
    with pytest.raises(SecretStoreUnavailable):
        store.protect(b"new")
    kc.read_status = None
    assert store.unprotect(blob) == b"mine"                            # unlocked: it works (nothing cached)


def test_a_denied_add_is_unavailable(kc: FakeKeychain) -> None:
    kc.add_status = -128
    with pytest.raises(SecretStoreUnavailable):
        keychain.MacSecretStore().protect(b"x")
    assert kc.items == {}


@pytest.mark.parametrize("status", [-34018, -26276, -25292, -25295, -36, -50])
def test_any_other_keychain_error_is_unavailable_too(kc: FakeKeychain, status: int) -> None:
    kc.add_status = status                                             # e.g. errSecMissingEntitlement
    with pytest.raises(SecretStoreUnavailable) as e:
        keychain.MacSecretStore().protect(b"x")
    assert e.value.errno == status and f"OSStatus {status}" in str(e.value)
    kc.add_status = None
    blob = keychain.MacSecretStore().protect(b"x")
    kc.read_status = status                                            # e.g. errSecInternalComponent
    for call in (lambda s: s.unprotect(blob), lambda s: s.protect(b"y")):
        with pytest.raises(SecretStoreUnavailable) as e:
            call(keychain.MacSecretStore())
        assert e.value.errno == status


def test_a_duplicate_that_cant_be_read_back_is_unavailable(kc: FakeKeychain) -> None:
    kc.add_status = keychain.DUPLICATE                                 # says it exists, but no item to read
    with pytest.raises(SecretStoreUnavailable) as e:
        keychain.MacSecretStore().protect(b"x")
    assert e.value.errno == keychain.DUPLICATE
    assert kc.items == {}


def test_a_keychain_error_keeps_the_save_as_it_is(kc: FakeKeychain, tmp_path: Any,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    from pixelcat import persistence
    from pixelcat.adapters.null import NullSaveMarks

    monkeypatch.setattr(persistence, "_locked", set())
    tmp_path = tmp_path / "data"
    store, marks = keychain.MacSecretStore(), NullSaveMarks()
    persistence.save_state(persistence.SavedState(), tmp_path, secrets=store, marks=marks)
    saved = (tmp_path / persistence.SAVE_NAME).read_bytes()
    kc.read_status = -26276                                            # errSecInternalComponent
    store = keychain.MacSecretStore()
    persistence.load_state(tmp_path, secrets=store, marks=marks)
    assert persistence.last_load == "locked"
    assert sorted(f.name for f in tmp_path.iterdir()) == sorted([persistence.SAVE_NAME, persistence.BACKUP_NAME])
    persistence.save_state(persistence.SavedState(), tmp_path, secrets=store, marks=marks)
    assert (tmp_path / persistence.SAVE_NAME).read_bytes() == saved   # not re-saved less protected


def test_another_cat_adding_the_key_first_is_fine(kc: FakeKeychain) -> None:
    theirs = keychain.MacSecretStore()
    kc.before_add = lambda: (setattr(kc, "before_add", None), theirs.protect(b"theirs"))
    blob = keychain.MacSecretStore().protect(b"mine")                  # its add says duplicate: read theirs
    assert theirs.unprotect(blob) == b"mine"
    assert len(kc.items) == 1


def test_a_strange_item_is_never_overwritten(kc: FakeKeychain) -> None:
    kc.items[("PixelCat-tests-never", "data-key-v1")] = {"data": b"short"}
    with pytest.raises(SecretStoreUnavailable, match="isn't a Pixel Cat data key"):
        keychain.MacSecretStore().protect(b"x")
    with pytest.raises(SecretStoreUnavailable):                       # the save is kept, not moved aside
        keychain.MacSecretStore().unprotect(b"PXK1" + keychain.key_id(b"short") + os.urandom(60))
    assert kc.items[("PixelCat-tests-never", "data-key-v1")] == {"data": b"short"}
    assert kc.module.called("SecItemAdd") == []


def test_the_service_follows_the_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PIXELCAT_KEYCHAIN_SERVICE")
    monkeypatch.setenv("PIXELCAT_INSTANCE", "-dev")
    assert keychain.service() == "PixelCat-dev"
    monkeypatch.delenv("PIXELCAT_INSTANCE")
    assert keychain.service() == "PixelCat"


def test_threads_share_one_key(kc: FakeKeychain) -> None:
    store = keychain.MacSecretStore()
    blobs: list[bytes] = []
    threads = [threading.Thread(target=lambda: blobs.append(store.protect(b"t"))) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(kc.module.called("SecItemAdd")) == 1
    assert {b[:12] for b in blobs} == {b"PXK1" + keychain.key_id(kc.key())}


# ------------------------------------------------------------------ the real Keychain
@pytest.mark.macos
def test_real_keychain_without_the_item_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read only: a service that doesn't exist (no prompt, nothing written)."""
    monkeypatch.setenv("PIXELCAT_KEYCHAIN_SERVICE", f"PixelCat-tests-absent-{uuid.uuid4().hex}")
    with pytest.raises(Unreadable, match="no Pixel Cat key"):
        keychain.MacSecretStore().unprotect(b"PXK1" + os.urandom(80))


@pytest.mark.macos_live
def test_real_keychain_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    import Security as S

    svc = f"PixelCat-tests-{uuid.uuid4().hex}"
    monkeypatch.setenv("PIXELCAT_KEYCHAIN_SERVICE", svc)
    try:
        blob = keychain.MacSecretStore().protect(b"live cat")
        assert keychain.MacSecretStore().unprotect(blob) == b"live cat"
    finally:
        status = S.SecItemDelete({S.kSecClass: S.kSecClassGenericPassword, S.kSecAttrService: svc,
                                  S.kSecAttrAccount: keychain.ACCOUNT})
        assert status in (0, keychain.NOT_FOUND)


# ------------------------------------------------------------------ self-update: hand-over of the key
def test_a_missing_key_item_on_read_is_key_missing(kc: FakeKeychain) -> None:
    from pixelcat.domain import KeyMissing

    store = keychain.MacSecretStore()
    blob = keychain.MacSecretStore().protect(b"x")
    del kc.items[("PixelCat-tests-never", keychain.ACCOUNT)]
    with pytest.raises(KeyMissing):
        store.unprotect(blob)
    assert issubclass(KeyMissing, Unreadable)


def test_adopting_a_key_re_writes_the_item_and_primes_the_cache(kc: FakeKeychain) -> None:
    old = keychain.MacSecretStore()
    blob = old.protect(b"save")
    new = keychain.MacSecretStore()
    keychain.adopt_key(new, keychain.export_key(old) or b"")
    assert len(kc.module.called("SecItemUpdate")) == 1 and not len(kc.module.called("SecItemCopyMatching")) > 1
    assert new.unprotect(blob) == b"save" and len(kc.module.called("SecItemCopyMatching")) == 1   # (old's read only)


def test_adopting_adds_the_item_when_there_is_none(kc: FakeKeychain) -> None:
    store = keychain.MacSecretStore()
    keychain.adopt_key(store, bytes(range(32)))
    assert kc.key() == bytes(range(32)) and keychain.key_exists(store)


def test_adopting_a_wrong_sized_key_or_a_refused_update_raises(kc: FakeKeychain) -> None:
    store = keychain.MacSecretStore()
    with pytest.raises(SecretStoreUnavailable):
        keychain.adopt_key(store, b"short")
    kc.update_status = -25293
    with pytest.raises(SecretStoreUnavailable):
        keychain.adopt_key(store, bytes(32))
    assert not keychain.key_exists(store)


def test_export_gives_this_runs_key_and_never_makes_one(kc: FakeKeychain) -> None:
    store = keychain.MacSecretStore()
    assert keychain.export_key(store) is None and not kc.items
    store.protect(b"x")
    assert keychain.export_key(store) == kc.key()
    kc.read_status = -128
    assert keychain.export_key(keychain.MacSecretStore()) is None


def test_key_exists_only_tells_about_this_run(kc: FakeKeychain) -> None:
    keychain.MacSecretStore().protect(b"x")
    fresh = keychain.MacSecretStore()
    assert not keychain.key_exists(fresh) and not len(kc.module.called("SecItemCopyMatching")) > 1
    fresh.protect(b"y")
    assert keychain.key_exists(fresh)


def test_deleting_the_key_item(kc: FakeKeychain) -> None:
    store = keychain.MacSecretStore()
    store.protect(b"x")
    keychain.delete_key(store)
    assert not kc.items and not keychain.key_exists(store)
    keychain.delete_key(store)                                         # nothing there: fine


def test_the_read_hooks_run_around_the_first_read_only(kc: FakeKeychain) -> None:
    calls: list[str] = []
    store = keychain.MacSecretStore()
    keychain.set_read_hooks(store, (lambda: calls.append("before"), lambda: calls.append("after")))
    store.protect(b"x")
    store.protect(b"y")
    assert calls == ["before", "after"]


def test_the_dev_channel_has_its_own_service(monkeypatch: pytest.MonkeyPatch) -> None:
    from pixelcat.updates import buildinfo

    monkeypatch.delenv("PIXELCAT_KEYCHAIN_SERVICE")
    monkeypatch.delenv("PIXELCAT_INSTANCE", raising=False)
    monkeypatch.setattr(buildinfo, "app_suffix", lambda: " Dev")
    assert keychain.service() == "PixelCat Dev"
    monkeypatch.setattr(buildinfo, "app_suffix", lambda: "")
    assert keychain.service() == "PixelCat"


def test_a_test_keychain_is_used_for_every_call(kc: FakeKeychain, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIXELCAT_TEST_KEYCHAIN", "/x/test.keychain-db")
    store = keychain.MacSecretStore()
    store.protect(b"x")
    attrs = kc.items[("PixelCat-tests-never", keychain.ACCOUNT)]
    assert attrs["use-keychain"] == "keychain:/x/test.keychain-db" and "search-list" not in attrs
    keychain.adopt_key(store, bytes(32))
    keychain.delete_key(store)
