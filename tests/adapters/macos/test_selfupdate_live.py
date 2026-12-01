"""The self-update against the real tools (opt in: ``PIXELCAT_MACOS_LIVE=1``): openssl, security, codesign,
hdiutil, ditto, xattr and Security.framework, on tiny bundles in a temporary folder, a throwaway keychain that is
deleted again and the real user keychain search list, which must come out exactly as it went in.  Nothing here
touches the real app, /Applications, the real data folder, the login keychain's items or any permission."""
from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from adapters.macos.sufakes import FakeHost, FakeStore
from pixelcat.adapters.macos import _objc, keychain
from pixelcat.adapters.macos.selfupdate import bundle, codesig, handoff, install
from pixelcat.adapters.macos.selfupdate.layout import Context, Layout
from pixelcat.adapters.macos.selfupdate.localsign import Signer
from pixelcat.domain.updates import Release

pytestmark = pytest.mark.macos_live

SECURITY = "/usr/bin/security"
CN = "Pixel Cat Live Test Signing"
BUNDLE_ID = "io.github.worstdevww.pixelcat.livetest"


def search_list() -> str:
    return subprocess.run([SECURITY, "list-keychains", "-d", "user"], capture_output=True, text=True,
                          timeout=30).stdout


def default_keychain() -> str:
    return subprocess.run([SECURITY, "default-keychain", "-d", "user"], capture_output=True, text=True,
                          timeout=30).stdout


@pytest.fixture(autouse=True)
def keychain_search_list_untouched(real_profile: None) -> Iterator[None]:
    """(The real HOME: ``security`` finds the user's search list there, not in the test's fake home.)"""
    before, default = search_list(), default_keychain()
    yield
    assert search_list() == before, "the user's keychain search list changed"
    assert default_keychain() == default, "the default keychain changed"


def tiny_app(root: Path, version: str, name: str = "Pixel Cat Live.app") -> Path:
    """A bundle with a real Mach-O main executable and a nested Mach-O helper (copies of /usr/bin tools)."""
    app = root / name
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Resources").mkdir()
    for src, dst in (("/usr/bin/true", app / "Contents" / "MacOS" / "PixelCat"),
                     ("/usr/bin/false", app / "Contents" / "Resources" / "helper")):
        shutil.copyfile(src, dst)                          # (not copy2: /usr/bin has the restricted flag)
        dst.chmod(0o755)
    (app / "Contents" / "Resources" / "data.txt").write_text("data")
    (app / "Contents" / "Resources" / "marker").write_text(version)
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": BUNDLE_ID, "CFBundleShortVersionString": version, "CFBundleExecutable": "PixelCat",
        "CFBundleName": "Pixel Cat Live", "CFBundlePackageType": "APPL"}))
    return app


def marker(app: Path) -> str:
    return (app / "Contents" / "Resources" / "marker").read_text()


def make_dmg(folder_with_app: Path, dmg: Path) -> Path:
    subprocess.run(["/usr/bin/hdiutil", "create", "-quiet", "-srcfolder", str(folder_with_app), "-format", "UDZO",
                    "-volname", "PixelCatLiveTest", str(dmg)], check=True, timeout=300)
    return dmg


@pytest.fixture
def signer(tmp_path: Path) -> Iterator[Signer]:
    sg = Signer(tmp_path / "signing", CN, FakeStore(), codesig.CodeSigning())
    try:
        yield sg
    finally:
        sg.repair_search_list()
        sg.remove_keychain()
        assert not sg.keychain.exists()


def test_identity_is_made_once_and_signing_is_inside_out_and_strict(signer: Signer, tmp_path: Path) -> None:
    first = signer.ensure_identity()
    assert first.created and signer.keychain.exists()
    assert signer.search_list() == [p for p in signer.search_list() if "local-signing" not in p]   # not left on it
    again = signer.ensure_identity()
    assert not again.created and again.sha1 == first.sha1

    app = tiny_app(tmp_path, "1.0")
    subprocess.run(["/usr/bin/xattr", "-wx", "com.apple.FinderInfo", "01" + "00" * 31, str(app / "Contents/Resources/data.txt")],
                   check=True)                                              # detritus: codesign would refuse it
    subprocess.run(["/usr/bin/xattr", "-w", "com.apple.quarantine", "0081;00000000;Test;", str(app)], check=True)
    bundle.strip_quarantine(app)
    assert "com.apple.quarantine" not in subprocess.run(["/usr/bin/xattr", "-r", str(app)], capture_output=True,
                                                         text=True).stdout
    machos, bundles = signer.signables(app)
    assert [p.name for p in machos] == ["helper"] and bundles == []         # (the main executable goes with the app)

    code = codesig.CodeSigning()
    signer.sign_bundle(app)
    assert signer.verify_bundle(app).ok and code.check_bundle(app).ok
    dr = code.bundle_requirement(app)
    assert dr and codesig.leaf_hash(dr) == first.sha1 and not codesig.is_adhoc(dr)
    assert signer.is_local(dr)
    assert signer.search_list() == [p for p in signer.search_list() if "local-signing" not in p]

    signer.sign_bundle(app)                                                 # signing again keeps the identity
    assert code.bundle_requirement(app) == dr and code.check_bundle(app).ok

    tampered = tmp_path / "tampered"
    shutil.copytree(app, tampered, symlinks=True)
    (tampered / "Contents" / "Resources" / "data.txt").write_text("changed")
    assert not code.check_bundle(tampered, dr).ok
    added = tmp_path / "added"
    shutil.copytree(app, added, symlinks=True)
    (added / "Contents" / "Resources" / "new.py").write_text("print('hi')")
    assert not code.check_bundle(added, dr).ok
    with (app / "Contents" / "Resources" / "helper").open("ab") as f:
        f.write(b"\0")
    assert not code.check_bundle(app, dr).ok                                # a changed Mach-O fails the strict check


def test_an_adhoc_signed_bundle_has_a_cdhash_dr_that_is_never_shared(tmp_path: Path) -> None:
    app = tiny_app(tmp_path, "1.0")
    subprocess.run(["/usr/bin/codesign", "--force", "--deep", "--sign", "-", str(app)], check=True,
                   capture_output=True)
    dr = codesig.CodeSigning().bundle_requirement(app)
    assert codesig.is_adhoc(dr) and codesig.CodeSigning().check_bundle(app).ok


def test_a_dmg_is_mounted_copied_and_unmounted(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    tiny_app(src, "2.0")
    dmg = make_dmg(src, tmp_path / "Live.dmg")
    mnt = tmp_path / "mnt"
    with bundle.mounted(dmg, mnt) as volume:
        app = bundle.app_in(volume)
        staged = tmp_path / "staged" / app.name
        staged.parent.mkdir()
        bundle.ditto(app, staged)
        assert bundle.check_info(staged, BUNDLE_ID, "2.0").version == "2.0"
        assert os.path.ismount(mnt)
    assert not os.path.ismount(mnt)
    bundle.unregister(staged)                                               # (never registered; harmless)


class LiveCode(codesig.CodeSigning):
    """Real signatures; "our own" DR is the one of the bundle that plays the running app."""

    def __init__(self, own_bundle: Path) -> None:
        self._own_bundle = own_bundle

    def own_requirement(self) -> str | None:
        return self.bundle_requirement(self._own_bundle)


class LiveWorld:
    def __init__(self, tmp: Path, signer: Signer) -> None:
        self.tmp, self.signer = tmp, signer
        self.data, self.apps = tmp / "data", tmp / "Applications"
        self.data.mkdir()
        self.apps.mkdir()
        (self.data / "save.dat").write_text("save-v1")
        self.app = tiny_app(self.apps, "1.0", "Pixel Cat.app")
        signer.ensure_identity()
        signer.sign_bundle(self.app)                                        # the "running" app: signed locally
        self.code = LiveCode(self.app)
        signer.code = self.code
        self.events: list[str] = []
        self.host = FakeHost(self.events)
        self.host.health_file, self.host.version = Layout(self.data).health, "2.0"
        self.store = FakeStore()
        self.failed: list[str] = []
        self.ctx = Context(Layout(self.data), self.app, BUNDLE_ID, "1.0", True)
        self.installer = install.Installer(self.ctx, signer, self.code, self.store, self.host.host,
                                           type("F", (), {"remember": lambda s, v: self.failed.append(v)})())
        self.ui = type("U", (), {"progress": lambda s, t: None, "info": lambda s, t: None,
                                 "ask": lambda s, t, c: c[0]})()

    def dmg(self, version: str) -> Path:
        src = self.tmp / f"src-{version}"
        src.mkdir()
        tiny_app(src, version)
        return make_dmg(src, self.tmp / f"Live-{version}.dmg")


def test_a_real_update_swaps_keeps_the_identity_and_one_backup(signer: Signer, tmp_path: Path) -> None:
    w = LiveWorld(tmp_path, signer)
    old_dr = w.code.bundle_requirement(w.app)
    w.host.script = [(0.1, "started"), (0.2, "ui_up")]
    result = w.installer.run_update(Release("2.0"), w.dmg("2.0"), w.ui)
    assert result.status == "relaunched", result.message
    assert marker(w.app) == "2.0" and marker(w.ctx.layout.backup_app(w.app)) == "1.0"
    assert w.code.bundle_requirement(w.app) == old_dr and w.code.check_bundle(w.app, old_dr).ok
    assert w.code.check_bundle(w.ctx.layout.backup_app(w.app), old_dr).ok
    assert not w.ctx.layout.previous_backup_app(w.app).exists() and not os.listdir(w.ctx.layout.staging)
    assert not os.path.ismount(w.ctx.layout.staging)


def test_a_real_rollback_restores_the_verified_backup_and_the_data(signer: Signer, tmp_path: Path) -> None:
    w = LiveWorld(tmp_path, signer)
    w.host.host.phase_seconds = 1.0
    w.host.on_open = lambda app: (w.data / "save.dat").write_text("CORRUPTED")
    result = w.installer.run_update(Release("2.0"), w.dmg("2.0"), w.ui)
    assert result.status == "rolled_back", result.message
    assert marker(w.app) == "1.0" and (w.data / "save.dat").read_text() == "save-v1"
    assert w.code.check_bundle(w.app).ok and w.failed == ["2.0"]
    failed = list(w.ctx.layout.failed.iterdir())
    assert [p.name for p in failed] == ["Pixel Cat-2.0.failed"] and marker(failed[0]) == "2.0"


def test_a_backup_that_was_tampered_with_is_not_restored(signer: Signer, tmp_path: Path) -> None:
    w = LiveWorld(tmp_path, signer)
    w.host.host.phase_seconds = 1.0
    w.host.on_open = lambda app: (w.ctx.layout.backup_app(w.app) / "Contents/Resources/data.txt").write_text("x")
    result = w.installer.run_update(Release("2.0"), w.dmg("2.0"), w.ui)
    assert result.status == "failed" and marker(w.app) == "2.0"


# ------------------------------------------------------------------ the handoff between two real processes
CHILD = textwrap.dedent("""
    import sys, time
    from pathlib import Path
    from pixelcat.adapters.macos.selfupdate import codesig, handoff
    folder, requirement, root, seconds = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), float(sys.argv[4])
    server = handoff.Server(folder, bytes(range(32)), requirement, [root], codesig.CodeSigning())
    server.start()
    time.sleep(seconds)
    server.stop()
""")


def handoff_case(server_requirement: str, root: str, client_requirement: str | None = None) -> bytes | None:
    """The old version (a child process) serves, the new one (this process) asks; both are the same Python
    binary, whose ad-hoc DR stands in for the shared one (``handoff.adopt`` itself refuses an ad-hoc DR)."""
    code = codesig.CodeSigning()
    own = code.own_requirement()
    assert own
    folder = handoff.new_socket_dir()
    repo = Path(__file__).resolve().parents[3]
    child = subprocess.Popen([sys.executable, "-c", CHILD, str(folder), server_requirement or own, root, "4"],
                             cwd=repo, env={**os.environ, "PYTHONPATH": str(repo)})
    try:
        for _ in range(100):
            if (folder / handoff.SOCKET_NAME).exists():
                break
            time.sleep(0.1)
        try:
            return handoff.receive(folder / handoff.SOCKET_NAME, client_requirement or own, [Path("/")], code)
        except handoff.HandoffError:
            return None
    finally:
        child.terminate()
        child.wait(10)
        shutil.rmtree(folder, ignore_errors=True)


def test_the_handoff_between_two_processes_with_the_same_dr() -> None:
    assert handoff_case("", "/") == bytes(range(32))


def test_a_server_requiring_another_dr_refuses_us() -> None:
    assert handoff_case('identifier "io.github.worstdevww.pixelcat.nobody"', "/") is None


def test_a_peer_outside_the_install_path_is_refused() -> None:
    assert handoff_case("", "/nonexistent-install-path") is None


def test_a_client_requiring_another_dr_refuses_the_server() -> None:
    assert handoff_case("", "/", client_requirement='identifier "io.github.worstdevww.pixelcat.nobody"') is None


# ------------------------------------------------------------------ the key item in a throwaway keychain
def test_the_data_key_is_handed_over_and_re_written_in_a_throwaway_keychain(tmp_path: Path, monkeypatch: Any) -> None:
    kc = tmp_path / "test.keychain-db"
    pw = "live-test-" + os.urandom(6).hex()
    subprocess.run([SECURITY, "-i"], input=f'create-keychain -p "{pw}" "{kc}"\nunlock-keychain -p "{pw}" "{kc}"\n'
                   f'set-keychain-settings "{kc}"\n', text=True, capture_output=True, timeout=60, check=True)
    monkeypatch.setenv("PIXELCAT_TEST_KEYCHAIN", str(kc))
    monkeypatch.setenv("PIXELCAT_KEYCHAIN_SERVICE", "PixelCat-live-test-" + os.urandom(4).hex())
    try:
        old, new = keychain.MacSecretStore(), keychain.MacSecretStore()
        blob = old.protect(b"live")
        assert keychain.key_exists(old)
        key = keychain.export_key(old)
        assert key and len(key) == 32
        keychain.adopt_key(new, key)
        assert new.unprotect(blob) == b"live"
        assert keychain.MacSecretStore().unprotect(blob) == b"live"         # read afresh from the keychain
        keychain.adopt_key(old, key)                                                   # the rollback re-writes it again
        keychain.delete_key(new)
        with pytest.raises(Exception, match="no Pixel Cat key"):
            keychain.MacSecretStore().unprotect(blob)
    finally:
        subprocess.run([SECURITY, "delete-keychain", str(kc)], capture_output=True, timeout=60)
    assert not kc.exists()
    assert _objc.run is not None


def test_an_attached_image_with_our_app_is_ejected_and_forgotten(tmp_path: Path) -> None:
    from pixelcat.adapters.macos.selfupdate import eject

    src = tmp_path / "src"
    src.mkdir()
    tiny_app(src, "1.0")
    volname = f"PixelCatEject{os.getpid()}"
    dmg = tmp_path / "eject.dmg"
    subprocess.run(["/usr/bin/hdiutil", "create", "-quiet", "-srcfolder", str(src), "-format", "UDZO", "-volname",
                    volname, str(dmg)], check=True, timeout=300)
    out = subprocess.run(["/usr/bin/hdiutil", "attach", "-nobrowse", "-plist", str(dmg)], check=True,
                         capture_output=True, timeout=120).stdout
    mount = next(Path(e["mount-point"]) for e in plistlib.loads(out)["system-entities"] if e.get("mount-point"))
    try:
        assert mount in bundle.attached_mounts()
        eject.eject_install_images(Context(Layout(tmp_path / "data"), None, BUNDLE_ID, "1.0", True))
        assert not mount.exists() and mount not in bundle.attached_mounts()
        assert not [p for p in bundle.registered_paths(BUNDLE_ID) if str(p).startswith("/Volumes/")]
    finally:
        if mount.exists():
            subprocess.run(["/usr/bin/hdiutil", "detach", "-force", str(mount)], capture_output=True, timeout=60)
        subprocess.run([bundle.LSREGISTER, "-u", str(mount / "Pixel Cat Live.app")], capture_output=True, timeout=30)
