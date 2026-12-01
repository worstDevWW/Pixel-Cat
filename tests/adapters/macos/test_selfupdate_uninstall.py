"""Uninstalling: the order (permissions reset while the app still exists), what stays without --delete-data."""
from __future__ import annotations

from pathlib import Path

import pytest

from adapters.macos.fakes import FakeModule
from adapters.macos.sufakes import FakeCode, FakeStore, FakeTools, make_bundle
from pixelcat.adapters.macos import _objc, system
from pixelcat.adapters.macos.selfupdate import bundle, localsign
from pixelcat.adapters.macos.selfupdate.layout import Context, Layout
from pixelcat.adapters.macos.selfupdate.localsign import Signer
from pixelcat.adapters.macos.selfupdate.uninstall import Uninstaller


class Setup:
    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tools = FakeTools()
        monkeypatch.setattr(_objc, "run", self.tools)
        self.events = self.tools.events
        self.data = tmp / "data"
        (self.data / "updates" / "backup").mkdir(parents=True)
        (self.data / "save.dat").write_text("x")
        self.app = make_bundle(tmp / "Applications" / "Pixel Cat.app", "1.0")
        self.marks = tmp / "marks.json"
        self.marks.write_text("[]")
        self.store = FakeStore()
        self.store.delete_key = lambda: self.events.append("delete keychain item")     # type: ignore[method-assign]
        self.signer = Signer(self.data / "signing", "Pixel Cat Dev Local Signing", self.store, FakeCode())
        self.signer.ensure_identity()
        self.events.clear()
        self.app_at_tccutil: bool | None = None
        self.tools.on_tccutil = lambda: setattr(self, "app_at_tccutil", self.app.exists())
        self.ctx = Context(Layout(self.data), self.app, "io.test.pixelcat", "1.0", True)

        def trash(url: object, result: object, error: object) -> tuple[bool, None, None]:
            self.events.append("trash")
            import shutil
            shutil.rmtree(self.app)
            return True, None, None
        monkeypatch.setattr(_objc, "FN", FakeModule(
            NSURL=FakeModule(fileURLWithPath_=lambda p: p),
            NSFileManager=FakeModule(defaultManager=lambda: FakeModule(trashItemAtURL_resultingItemURL_error_=trash))))
        self.uninstaller = Uninstaller(self.ctx, self.signer, self.store,
                                       lambda: self.events.append("autostart off") or True, lambda: self.marks)


@pytest.fixture
def s(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    return Setup(tmp_path, monkeypatch)


def test_the_order_of_a_full_uninstall(s: Setup) -> None:
    result = s.uninstaller.run(Path("/Users/x/Documents/Pixel Cat progress.json"))
    assert result.ok and "Pixel Cat progress.json" in result.message
    assert s.events == ["autostart off", "tccutil reset All io.test.pixelcat", "lsregister -u Pixel Cat.app",
                        "delete keychain item", "delete-keychain", "trash"]
    assert s.app_at_tccutil is True                                          # tccutil ran while the app existed
    assert not s.data.exists() and not s.marks.exists() and not s.app.exists()


def test_the_search_list_is_repaired_before_the_signing_keychain_goes(s: Setup) -> None:
    s.tools.search_list = [s.tools.search_list[0], str(s.signer.keychain)]
    s.uninstaller.run(None)
    assert s.tools.search_list == s.tools.search_list[:1]
    assert s.events.index("list-keychains -s") < s.events.index("delete-keychain")


def test_without_delete_data_the_data_the_signing_key_and_the_item_stay(s: Setup) -> None:
    result = s.uninstaller.run(None, delete_data=False)
    assert result.ok and "kept" in result.message
    assert (s.data / "save.dat").exists() and s.signer.keychain.exists() and s.marks.exists()
    assert "delete keychain item" not in s.events and "delete-keychain" not in s.events
    assert not (s.data / "updates").exists() and not s.app.exists()           # the update files and the app go


def test_a_failing_step_is_reported_and_the_rest_still_runs(s: Setup) -> None:
    def boom() -> None:
        raise OSError("the Keychain said no")
    s.store.delete_key = boom                                                # type: ignore[method-assign]
    result = s.uninstaller.run(None)
    assert not result.ok and not result.nothing_done and "deleting the Keychain item" in result.message
    assert "trash" in s.events and not s.data.exists()


def test_autostart_that_wont_turn_off_changes_nothing(s: Setup) -> None:
    def boom() -> bool:
        raise OSError("launchctl said no")
    s.uninstaller.autostart_off = boom
    result = s.uninstaller.run(None)
    assert not result.ok and result.nothing_done and "turning off start at login" in result.message
    assert s.data.exists() and s.app.exists()


@pytest.mark.parametrize("tool", ["tccutil", "lsregister"])
def test_a_failure_before_the_first_deletion_changes_nothing(s: Setup, tool: str) -> None:
    s.tools.fail[tool] = 1
    result = s.uninstaller.run(None)
    assert not result.ok and result.nothing_done
    assert s.data.exists() and s.app.exists() and s.marks.exists()
    assert "delete keychain item" not in s.events and "trash" not in s.events


def test_a_source_run_has_no_app_to_trash(s: Setup) -> None:
    s.uninstaller.ctx = Context(s.ctx.layout, None, "io.test.pixelcat", "1.0", True)
    assert s.uninstaller.run(None).ok and "trash" not in s.events and not any("lsregister" in e for e in s.events)


def test_the_instance_lock_can_be_released_and_taken_again(isolated_dirs: Path) -> None:
    sysm = system.MacSystem()
    assert sysm.acquire_single_instance() is True
    system.release_single_instance()
    assert system._lock_file is None
    import fcntl

    from pixelcat import paths
    other = open(paths.data_dir() / f"instance{sysm.instance}.lock", "a+")
    try:
        fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)             # free: the new version can take it
        fcntl.flock(other.fileno(), fcntl.LOCK_UN)
    finally:
        other.close()
    assert sysm.acquire_single_instance() is True
    system.release_single_instance()
