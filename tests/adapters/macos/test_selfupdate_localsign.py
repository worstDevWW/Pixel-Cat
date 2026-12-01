"""The local signing identity and signing a bundle: made once, search-list window, inside-out order (fake tools)."""
from __future__ import annotations

import os
import plistlib
import stat
from pathlib import Path

import pytest

from adapters.macos.sufakes import LOGIN, SHA1, FakeCode, FakeSealer, FakeTools
from pixelcat.adapters.macos import _objc
from pixelcat.adapters.macos.selfupdate import codesig, localsign
from pixelcat.adapters.macos.selfupdate.localsign import IdentityUnusable, SigningError, Signer

MACHO = b"\xcf\xfa\xed\xfe" + b"\x00" * 12


@pytest.fixture
def tools(monkeypatch: pytest.MonkeyPatch) -> FakeTools:
    fake = FakeTools()
    monkeypatch.setattr(_objc, "run", fake)
    return fake


@pytest.fixture
def signer(tmp_path: Path, tools: FakeTools) -> Signer:
    return Signer(tmp_path / "signing", "Pixel Cat Dev Local Signing", FakeSealer(), FakeCode())


def make_app(root: Path) -> Path:
    app = root / "Pixel Cat.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "PixelCat"}))
    (app / "Contents" / "MacOS" / "PixelCat").write_bytes(MACHO)
    fw = app / "Contents" / "Frameworks" / "Python.framework" / "Versions" / "3.13"
    (fw / "Resources").mkdir(parents=True)
    (fw / "Python").write_bytes(MACHO)
    os.symlink("3.13", fw.parent / "Current")
    deep = app / "Contents" / "Frameworks" / "lib" / "deeper"
    deep.mkdir(parents=True)
    (deep / "a.so").write_bytes(MACHO)
    (app / "Contents" / "Frameworks" / "b.dylib").write_bytes(MACHO)
    (app / "Contents" / "Resources").mkdir()
    (app / "Contents" / "Resources" / "data.txt").write_text("not code")
    (app / "Contents" / "Resources" / "Java.class").write_bytes(b"\xca\xfe\xba\xbe\x00\x00\x00\x34")  # not Mach-O
    return app


def test_the_identity_is_made_once_and_never_again(signer: Signer, tools: FakeTools) -> None:
    first = signer.ensure_identity()
    assert first.created and first.sha1 == SHA1 and signer.sha1() == SHA1
    assert stat.S_IMODE(signer.dir.stat().st_mode) == 0o700
    before = len(tools.calls)
    second = signer.ensure_identity()
    assert not second.created and second.sha1 == SHA1
    assert not any(c[0].endswith("openssl") for c in tools.calls[before:])
    assert sum(c[0].endswith("openssl") and c[1] == "req" for c in tools.calls) == 1


def test_reusing_the_identity_leaves_the_keychain_locked(signer: Signer, tools: FakeTools) -> None:
    signer.ensure_identity()
    tools.locked = False
    signer.ensure_identity()
    assert tools.locked
    tools.locked = False
    tools.identity_imported = False                         # the identity is gone: the check fails, still locked
    with pytest.raises(IdentityUnusable):
        signer.ensure_identity()
    assert tools.locked


def test_an_empty_search_list_is_never_written_back(signer: Signer, tools: FakeTools) -> None:
    tools.search_list = []
    with pytest.raises(SigningError, match="empty"):
        signer.ensure_identity()
    with pytest.raises(SigningError, match="empty"):
        signer._set_search_list([])
    assert not any(c[:2] == [localsign.SECURITY, "list-keychains"] and "-s" in c for c in tools.calls)
    assert signer.metadata() is None


def test_no_password_in_argv_and_the_plain_file_is_private(signer: Signer, tools: FakeTools) -> None:
    signer.ensure_identity()
    pw = tools.password
    assert pw and (signer.dir / localsign.PASSWORD_FILE).read_text() == pw
    assert stat.S_IMODE((signer.dir / localsign.PASSWORD_FILE).stat().st_mode) == 0o600
    p12_pw = next(e["PIXELCAT_P12PW"] for e in tools.envs if e)
    for argv in tools.calls:
        assert not any(pw in a or p12_pw in a for a in argv)
    assert any(pw in (i or "") for i in tools.inputs)                    # only on stdin of security -i
    assert any(a.startswith("env:") for argv in tools.calls for a in argv)
    assert not (signer.dir / "newid").exists() and not list(signer.dir.glob("newid-*"))   # key material is gone


def test_the_common_name_has_the_dev_suffix() -> None:
    assert localsign.common_name(True) == "Pixel Cat Dev Local Signing"
    assert localsign.common_name(False) == "Pixel Cat Local Signing"


def test_creating_leaves_the_keychain_locked_and_the_search_list_alone(signer: Signer, tools: FakeTools) -> None:
    signer.ensure_identity()
    assert tools.locked and tools.search_list == [LOGIN]


def test_a_deleted_keychain_is_never_recreated(signer: Signer, tools: FakeTools) -> None:
    signer.ensure_identity()
    signer.keychain.unlink()
    with pytest.raises(IdentityUnusable):
        signer.ensure_identity()
    assert sum(c[0].endswith("openssl") and c[1] == "req" for c in tools.calls) == 1


def test_a_keychain_without_its_identity_is_never_recreated(signer: Signer, tools: FakeTools) -> None:
    signer.ensure_identity()
    tools.identity_imported = False
    with pytest.raises(IdentityUnusable):
        signer.ensure_identity()


def test_a_first_attempt_that_never_finished_starts_clean(signer: Signer, tools: FakeTools) -> None:
    signer.dir.mkdir(parents=True)
    signer.keychain.write_text("half")                                   # no identity.json: nothing was signed
    assert signer.ensure_identity().created
    assert "delete-keychain" in tools.events


def test_a_failing_step_while_making_it_cleans_up_and_restores_the_list(signer: Signer, tools: FakeTools) -> None:
    tools.fail["security:import"] = -25264
    with pytest.raises(SigningError, match="import"):
        signer.ensure_identity()
    assert signer.metadata() is None and tools.search_list == [LOGIN] and tools.locked
    assert not list(signer.dir.glob("newid-*"))


def test_signing_runs_inside_the_search_list_window_and_restores_it(signer: Signer, tools: FakeTools,
                                                                    tmp_path: Path) -> None:
    app = make_app(tmp_path)
    signer.sign_bundle(app)
    assert tools.signed and all(lst == [LOGIN, str(signer.keychain)] for lst in tools.search_lists_at_sign)
    assert tools.search_list == [LOGIN] and tools.locked
    assert tools.events.index("list-keychains -s") < tools.events.index("codesign Pixel Cat.app")
    assert tools.events[-1] == "lock-keychain"


def test_a_failing_codesign_still_restores_the_list_and_locks(signer: Signer, tools: FakeTools,
                                                              tmp_path: Path) -> None:
    app = make_app(tmp_path)
    tools.fail["codesign:b.dylib"] = 1
    with pytest.raises(SigningError, match="b.dylib"):
        signer.sign_bundle(app)
    assert tools.search_list == [LOGIN] and tools.locked
    assert "codesign Pixel Cat.app" not in tools.events


def test_a_search_list_that_can_not_be_restored_is_an_error(signer: Signer, tools: FakeTools, tmp_path: Path) -> None:
    app = make_app(tmp_path)
    signer.ensure_identity()
    tools.refuse_restore = True
    with pytest.raises(SigningError, match="search list"):
        signer.sign_bundle(app)


def test_a_crash_inside_the_window_is_repaired_at_the_next_start(signer: Signer, tools: FakeTools) -> None:
    signer.ensure_identity()
    tools.search_list = [LOGIN, str(signer.keychain)]                    # the old process died inside the window
    assert signer.repair_search_list() is True
    assert tools.search_list == [LOGIN]
    assert signer.repair_search_list() is False                          # nothing to do the second time


def test_repair_never_empties_the_list(signer: Signer, tools: FakeTools) -> None:
    tools.search_list = [str(signer.keychain)]
    assert signer.repair_search_list() is False and tools.search_list == [str(signer.keychain)]


def test_signing_goes_inside_out_with_no_runtime_and_no_timestamp(signer: Signer, tools: FakeTools,
                                                                  tmp_path: Path) -> None:
    app = make_app(tmp_path)
    signer.sign_bundle(app)
    names = [Path(p).name for p in tools.signed]
    assert names[-1] == "Pixel Cat.app"                                  # the app last
    assert "PixelCat" not in names                                       # the main executable goes with the app
    assert names.index("a.so") < names.index("b.dylib")                  # deeper files first
    assert names.index("Python") < names.index("3.13")                   # then the framework (at its version folder)
    assert "Java.class" not in names and "data.txt" not in names
    sign = [c for c in tools.calls if c[0].endswith("codesign")]
    assert all("--timestamp=none" in c and "runtime" not in " ".join(c) and "--deep" not in c for c in sign)
    assert all(SHA1 in c for c in sign)


def test_finder_detritus_is_cleared_only_when_there_is_some(signer: Signer, tools: FakeTools, tmp_path: Path) -> None:
    app = make_app(tmp_path)
    signer.sign_bundle(app)
    assert not any(e.startswith("xattr -cr") for e in tools.events)
    tools.xattrs = f"{app}/Contents/Resources/x: com.apple.FinderInfo\n"
    signer.sign_bundle(app)
    assert any(e.startswith("xattr -cr") for e in tools.events)


def test_verify_wants_the_local_identity_in_the_dr(signer: Signer, tools: FakeTools, tmp_path: Path) -> None:
    app = make_app(tmp_path)
    signer.ensure_identity()
    assert signer.verify_bundle(app).ok
    signer.code.bundles[str(app)] = 'cdhash H"00"'                       # type: ignore[attr-defined]
    assert not signer.verify_bundle(app).ok
    signer.code.bundles[str(app)] = None                                 # type: ignore[attr-defined]
    assert not signer.verify_bundle(app).ok
    signer.code.bundles.clear()                                          # type: ignore[attr-defined]
    tools.fail["codesign:verify"] = 1
    assert "codesign" in signer.verify_bundle(app).reason


def test_the_password_is_sealed_only_once_the_key_exists(signer: Signer, tools: FakeTools) -> None:
    signer.ensure_identity()
    plain = signer.dir / localsign.PASSWORD_FILE
    assert signer.seal_password() is False and plain.exists()           # no data key yet: A5
    signer.sealer.exists = True                                          # type: ignore[union-attr]
    assert signer.seal_password() is True
    assert not plain.exists() and (signer.dir / localsign.SEALED_FILE).exists()
    assert stat.S_IMODE((signer.dir / localsign.SEALED_FILE).stat().st_mode) == 0o600
    assert signer.password() == tools.password
    signer.ensure_identity()                                             # unlocks with the sealed one


def test_a_sealed_password_whose_key_is_gone_makes_the_identity_unusable(signer: Signer, tools: FakeTools) -> None:
    signer.ensure_identity()
    signer.sealer.exists = True                                          # type: ignore[union-attr]
    signer.seal_password()
    signer.sealer.missing = True                                         # type: ignore[union-attr]
    with pytest.raises(IdentityUnusable):
        signer.ensure_identity()


def test_dr_helpers() -> None:
    dr = f'identifier "x" and certificate leaf = H"{SHA1.lower()}"'
    assert codesig.leaf_hash(dr) == SHA1
    assert codesig.leaf_hash('cdhash H"00"') is None and codesig.is_adhoc('cdhash H"00"') and codesig.is_adhoc(None)
    assert not codesig.is_adhoc(dr)
