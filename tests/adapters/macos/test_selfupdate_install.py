"""Installing an update in place: stage, sign, swap with one backup, health phases, rollback incl. data (fake tools)."""
from __future__ import annotations

import errno
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from adapters.macos.sufakes import FakeCode, FakeHost, FakeStore, FakeTools, make_bundle, marker
from pixelcat.adapters.macos import _objc
from pixelcat.adapters.macos.selfupdate import bundle, codesig, health, install
from pixelcat.adapters.macos.selfupdate.layout import Context, Layout
from pixelcat.adapters.macos.selfupdate.localsign import Signer
from pixelcat.domain.updates import Release

OWN = 'identifier "io.test.pixelcat" and certificate leaf = H"' + "AB" * 20 + '"'


class Ui:
    def __init__(self) -> None:
        self.texts: list[str] = []

    def progress(self, text: str) -> None:
        self.texts.append(text)

    def info(self, text: str) -> None:
        self.texts.append(text)

    def ask(self, text: str, choices: list[str]) -> str:
        return choices[0]


class Failed:
    def __init__(self) -> None:
        self.versions: list[str] = []

    def remember(self, version: str) -> None:
        self.versions.append(version)


class World:
    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp = tmp
        self.tools = FakeTools()
        monkeypatch.setattr(_objc, "run", self.tools)
        self.data, self.apps = tmp / "data", tmp / "Applications"
        self.data.mkdir()
        self.apps.mkdir()
        self.install = make_bundle(self.apps / "Pixel Cat.app", "1.0")
        (self.data / "save.dat").write_text("save-v1")
        (self.data / "keys.dat").write_text("keys-v1")
        (self.data / "chats").mkdir()
        (self.data / "chats" / "a.json").write_text("chat-v1")
        self.layout = Layout(self.data)
        self.ctx = Context(self.layout, self.install, "io.test.pixelcat", "1.0", True)
        self.code = FakeCode(OWN)
        self.store = FakeStore()
        self.failed = Failed()
        self.fake_host = FakeHost(self.tools.events)
        self.fake_host.health_file, self.fake_host.version = self.layout.health, "2.0"
        self.signer = Signer(self.layout.signing, "Pixel Cat Dev Local Signing", self.store, self.code)
        self.signer.ensure_identity()
        self.tools.events.clear()
        self.installer = install.Installer(self.ctx, self.signer, self.code, self.store, self.fake_host.host,
                                           self.failed)
        self.ui = Ui()
        self.release = Release("2.0")

    def dmg(self, version: str = "2.0", bundle_id: str = "io.test.pixelcat", info_version: str | None = None) -> Path:
        content = self.tmp / f"dmg-{version}"
        shutil.rmtree(content, ignore_errors=True)
        content.mkdir()
        make_bundle(content / "Pixel Cat.app", info_version or version, bundle_id, marker=version)
        path = self.tmp / f"Pixel-Cat-{version}.dmg"
        path.write_bytes(b"dmg")
        self.tools.dmgs[path] = content
        return path

    def healthy_after(self, seconds: float = 3) -> None:
        self.fake_host.script = [(0.5, "started"), (1.0, "starting_ui"), (seconds, "ui_up")]

    def update(self, dmg: Path | None = None) -> Any:
        return self.installer.run_update(self.release, dmg or self.dmg(), self.ui)


@pytest.fixture
def w(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


def test_a_healthy_update_swaps_keeps_one_backup_and_asks_the_caller_to_quit(w: World) -> None:
    w.healthy_after()
    result = w.update()
    assert result.status == "relaunched"
    assert marker(w.install) == "2.0" and marker(w.layout.backup_app(w.install)) == "1.0"
    assert not w.layout.previous_backup_app(w.install).exists() and not any(w.layout.staging.iterdir())
    assert w.layout.backup_app(w.install).suffix == ".bak" and not w.layout.backup_app(w.install).name.endswith(".app")
    pending = json.loads(w.layout.pending.read_text())
    assert pending["kind"] == "update" and pending["to"] == "2.0" and pending["old_pid"] == os.getpid()
    assert pending["socket"] and not Path(pending["socket"]).exists()        # served, and stopped once healthy


def test_the_order_of_an_update(w: World) -> None:
    w.healthy_after()
    w.update()
    ev = w.tools.events
    order = ["attach", "detach", "xattr -dr com.apple.quarantine", "codesign Pixel Cat.app", "release_lock", "open Pixel Cat.app"]
    positions = [ev.index(e) for e in order]
    assert positions == sorted(positions)                                   # quarantine is stripped before signing
    assert (w.layout.backup_data / "save.dat").read_text() == "save-v1"     # the data copy is next to the backup


def test_the_data_is_copied_with_a_manifest(w: World) -> None:
    w.healthy_after()
    w.update()
    d = w.layout.backup_data
    assert (d / "keys.dat").read_text() == "keys-v1" and (d / "chats" / "a.json").read_text() == "chat-v1"
    assert json.loads((d / "manifest.json").read_text()) == {"files": ["save.dat", "keys.dat"], "dirs": ["chats"]}


def test_a_second_update_keeps_only_the_previous_version(w: World) -> None:
    w.healthy_after()
    w.update()
    w.ctx = Context(w.layout, w.install, "io.test.pixelcat", "2.0", True)
    w.installer = install.Installer(w.ctx, w.signer, w.code, w.store, w.fake_host.host, w.failed)
    w.fake_host.version, w.release = "3.0", Release("3.0")
    w.fake_host.opened_at = None
    w.healthy_after()
    assert w.update(w.dmg("3.0")).status == "relaunched"
    assert marker(w.install) == "3.0" and marker(w.layout.backup_app(w.install)) == "2.0"
    assert [p.name for p in w.layout.backup.iterdir() if p.name != "data"] == ["Pixel Cat.app.bak"]


def test_a_swap_that_fails_midway_puts_everything_back(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    w.healthy_after()
    w.update()                                                               # now a backup (1.0) exists
    w.ctx = Context(w.layout, w.install, "io.test.pixelcat", "2.0", True)
    w.installer = install.Installer(w.ctx, w.signer, w.code, w.store, w.fake_host.host, w.failed)
    real_move = bundle.move

    def failing(src: Path, dst: Path) -> None:
        if src.name == "Pixel Cat.app" and src.parent.name == "app":        # staged -> installed
            raise OSError(13, "Permission denied")
        real_move(src, dst)
    monkeypatch.setattr(bundle, "move", failing)
    w.fake_host.version, w.release = "3.0", Release("3.0")
    result = w.update(w.dmg("3.0"))
    assert result.status == "failed" and "Nothing was changed" in result.message
    assert marker(w.install) == "2.0" and marker(w.layout.backup_app(w.install)) == "1.0"
    assert not w.layout.previous_backup_app(w.install).exists()
    assert w.tools.events.count("release_lock") == 1                         # (the first update's) never started it


def test_the_lock_is_released_before_the_new_version_starts(w: World) -> None:
    w.healthy_after()
    w.update()
    assert w.tools.events.index("release_lock") < w.tools.events.index("open Pixel Cat.app")


def test_an_unhealthy_update_rolls_back_the_app_and_the_data(w: World) -> None:
    def new_version_runs_and_dies(app: Path) -> None:
        if len(w.fake_host.opens) > 1:
            return                                                           # (the relaunch of the old one)
        (w.data / "save.dat").write_text("CORRUPTED")
        (w.data / "chats" / "b.json").write_text("new")
        (w.data / "save.bak").write_text("made by 2.0")
    w.fake_host.on_open = new_version_runs_and_dies
    result = w.update()                                                      # no health ever: the 45 s run out
    assert result.status == "rolled_back" and "2.0" in result.message
    assert marker(w.install) == "1.0" and not w.layout.backup_app(w.install).exists()
    assert (w.data / "save.dat").read_text() == "save-v1" and (w.data / "keys.dat").read_text() == "keys-v1"
    assert not (w.data / "save.bak").exists() and not (w.data / "chats" / "b.json").exists()
    assert (w.data / "chats" / "a.json").read_text() == "chat-v1"
    failed = list(w.layout.failed.iterdir())
    assert [p.name for p in failed] == ["Pixel Cat-2.0.failed"] and marker(failed[0]) == "2.0"
    assert w.failed.versions == ["2.0"]
    assert not w.layout.pending.exists()
    assert w.fake_host.opens == [w.install]                                  # the running app carries on ...
    assert w.tools.events.count("acquire_lock") == 1                         # ... and holds the lock again
    assert w.tools.events.index("kill Pixel Cat.app") > w.tools.events.index("open Pixel Cat.app")


def second_update_world(w: World) -> None:
    w.healthy_after()
    w.update()                                                               # installed 2.0, backup 1.0
    w.ctx = Context(w.layout, w.install, "io.test.pixelcat", "2.0", True)
    w.installer = install.Installer(w.ctx, w.signer, w.code, w.store, w.fake_host.host, w.failed)
    w.fake_host.version, w.release = "3.0", Release("3.0")
    w.fake_host.opened_at = None
    w.fake_host.script = []


def test_the_version_before_the_backup_is_kept_until_the_new_one_is_healthy_and_comes_back_on_a_rollback(w: World) -> None:
    second_update_world(w)
    prev = w.layout.previous_backup_app(w.install)
    seen: list[bool] = []
    w.fake_host.on_open = lambda app: seen.append(prev.exists() and marker(prev) == "1.0")
    result = w.update(w.dmg("3.0"))                                          # 3.0 never comes up
    assert result.status == "rolled_back" and seen[0] is True
    assert marker(w.install) == "2.0" and marker(w.layout.backup_app(w.install)) == "1.0" and not prev.exists()


def test_a_rollback_that_cant_put_the_old_version_back_says_so_and_clears_the_pending_file(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    real_move = bundle.move

    def failing(src: Path, dst: Path) -> bool:
        if src == w.layout.backup_app(w.install) and dst == w.install:
            raise OSError(13, "Permission denied")
        return real_move(src, dst)
    monkeypatch.setattr(bundle, "move", failing)
    w.fake_host.on_open = lambda app: None
    result = w.update()
    assert result.status == "failed" and "couldn't be put back" in result.message and str(w.layout.backup) in result.message
    assert not w.layout.pending.exists() and w.tools.events.count("acquire_lock") == 1


def test_the_data_is_restored_through_temporary_files(w: World) -> None:
    w.fake_host.on_open = lambda app: ((w.data / "save.dat").write_text("CORRUPTED"),
                                       (w.data / "chats" / "b.json").write_text("new"))[0] if len(w.fake_host.opens) == 1 else None
    assert w.update().status == "rolled_back"
    assert (w.data / "save.dat").read_text() == "save-v1" and sorted(p.name for p in (w.data / "chats").iterdir()) == ["a.json"]
    assert not [p for p in w.data.iterdir() if p.name.startswith(".")]       # no temp or old folders left


def test_a_rollback_by_copying_relaunches_the_restored_app_and_the_caller_quits(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    real_rename = os.rename

    def rename(src: Any, dst: Any) -> None:
        if Path(src) == w.layout.backup_app(w.install) and Path(dst) == w.install:
            raise OSError(errno.EXDEV, "cross-device")                       # (backup on another volume)
        real_rename(src, dst)
    monkeypatch.setattr(os, "rename", rename)
    w.fake_host.on_open = lambda app: None
    result = w.update()
    assert result.status == "relaunched" and marker(w.install) == "1.0" and w.failed.versions == ["2.0"]
    assert w.fake_host.opens == [w.install, w.install] and "acquire_lock" not in w.tools.events


def test_a_rollback_reclaims_the_keychain_item_before_relaunching(w: World) -> None:
    w.update()
    assert w.store.adopted == [bytes(range(32))]


def test_only_the_newest_failed_bundle_is_kept(w: World) -> None:
    older = w.layout.failed / "Pixel Cat-0.9.failed"
    older.mkdir(parents=True)
    w.update()
    assert [p.name for p in w.layout.failed.iterdir()] == ["Pixel Cat-2.0.failed"]


def test_the_default_after_a_rollback_is_to_carry_on() -> None:
    assert install.RELAUNCH_AFTER_ROLLBACK is False


def test_the_backup_is_verified_before_anything_is_restored(w: World) -> None:
    w.fake_host.on_open = lambda app: w.code.invalid.add(str(w.layout.backup_app(w.install)))
    result = w.update()
    assert result.status == "failed" and "check" in result.message
    assert marker(w.install) == "2.0" and w.layout.backup_app(w.install).exists()     # nothing moved
    assert not w.layout.failed.exists() and w.tools.events.count("acquire_lock") == 1
    assert w.failed.versions == []


def test_a_new_version_that_cant_even_be_started_is_rolled_back(w: World) -> None:
    w.fake_host.open_error = bundle.BundleError("couldn't start")
    result = w.update()
    assert result.status == "rolled_back" and marker(w.install) == "1.0" and w.failed.versions == ["2.0"]


def test_a_restored_app_that_cant_be_relaunched_says_so(w: World) -> None:
    w.fake_host.open_error = bundle.BundleError("couldn't start")
    staged = w.installer.stage_from_dmg(w.dmg(), "2.0", w.ui)
    outcome = w.installer.commit(staged, "update", "2.0", w.ui, relaunch_on_rollback=True)
    assert outcome.status == "failed" and "open it yourself" in outcome.message
    assert marker(w.install) == "1.0" and "acquire_lock" in w.tools.events


def test_a_rollback_can_relaunch_the_restored_app_instead(w: World) -> None:
    w.fake_host.on_open = lambda app: None
    staged = w.installer.stage_from_dmg(w.dmg(), "2.0", w.ui)
    outcome = w.installer.commit(staged, "update", "2.0", w.ui, relaunch_on_rollback=True)
    assert outcome.status == "rolled_back" and "acquire_lock" not in w.tools.events      # the new instance locks
    assert w.fake_host.opens == [w.install, w.install]


def test_an_update_for_another_app_is_refused_before_anything_changes(w: World) -> None:
    result = w.update(w.dmg(bundle_id="com.evil.app"))
    assert result.status == "failed" and "another app" in result.message
    assert marker(w.install) == "1.0" and not w.layout.backup.exists() and not any(w.layout.staging.iterdir())
    assert "codesign Pixel Cat.app" not in w.tools.events


@pytest.mark.parametrize("announced, plist", [("2.0", "1.9"), ("1.0", "1.0"), ("0.5", "0.5")])
def test_the_version_must_be_the_announced_and_newer(w: World, announced: str, plist: str) -> None:
    w.release = Release(announced)
    result = w.update(w.dmg(announced, info_version=plist))
    assert result.status == "failed" and marker(w.install) == "1.0"


def test_a_copy_not_signed_with_our_identity_does_not_update(w: World) -> None:
    w.code.own = 'cdhash H"00"'
    result = w.update()
    assert result.status == "failed" and "isn't set up" in result.message and not w.layout.backup.exists()


def test_a_signing_failure_changes_nothing(w: World) -> None:
    w.tools.fail["codesign:Pixel Cat.app"] = 1
    result = w.update()
    assert result.status == "failed" and marker(w.install) == "1.0" and not w.layout.backup.exists()
    assert not any(w.layout.staging.iterdir()) and w.tools.search_list == w.tools.search_list[:1]


def test_a_staged_bundle_with_another_dr_than_ours_is_refused(w: World) -> None:
    real = w.code.bundle_requirement
    w.code.bundle_requirement = lambda p: 'cdhash H"1"' if "staging" in str(p) else real(p)    # type: ignore[method-assign]
    w.signer.code = w.code
    result = w.update()
    assert result.status == "failed" and marker(w.install) == "1.0"


def test_a_lost_signing_identity_says_so(w: World) -> None:
    w.signer.keychain.unlink()
    result = w.update()
    assert result.status == "failed" and "Download it again" in result.message and marker(w.install) == "1.0"


def test_no_handoff_server_when_the_new_dr_differs(w: World) -> None:
    real = w.code.bundle_requirement
    calls = {"n": 0}

    def bundle_requirement(path: Path) -> str | None:
        calls["n"] += 1
        return real(path) if "staging" in str(path) or calls["n"] < 3 else 'cdhash H"1"'
    w.code.bundle_requirement = bundle_requirement                       # type: ignore[method-assign]
    w.healthy_after()
    w.update()
    assert json.loads(w.layout.pending.read_text())["socket"] is None


# ------------------------------------------------------------------ the health phases
def run_wait(script: list[tuple[float, str]], alive: set[int] | None = None, limit: float = 600) -> tuple[health.Verdict, float]:
    clock = {"now": 0.0}
    state: dict[str, Any] = {}

    def read() -> dict | None:
        due = [s for s in script if s[0] <= clock["now"]]
        if not due:
            return None
        t, phase = due[-1]
        return {"version": "2.0", "pid": 7, "phase": phase, "t": t}

    def sleep(s: float) -> None:
        clock["now"] += s
        assert clock["now"] < limit, "waited for ever"
    verdict = health.wait_healthy(read, "2.0", 1, lambda pid: pid in (alive if alive is not None else {7}),
                                  lambda: clock["now"], sleep)
    return verdict, clock["now"]


def test_ui_up_is_healthy() -> None:
    verdict, _ = run_wait([(1, "started"), (2, "starting_ui"), (3, "ui_up")])
    assert verdict.healthy


def test_a_silent_new_process_times_out_after_45_seconds() -> None:
    verdict, t = run_wait([])
    assert not verdict.healthy and "never started" in verdict.reason and 45 < t < 46


def test_the_deadline_restarts_with_every_phase_change() -> None:
    verdict, t = run_wait([(40, "started"), (80, "starting_ui"), (120, "ui_up")])
    assert verdict.healthy and t < 121


def test_a_phase_that_stays_too_long_is_unhealthy() -> None:
    verdict, t = run_wait([(1, "started"), (2, "starting_ui")])
    assert not verdict.healthy and "starting_ui" in verdict.reason and 47 < t < 48


def test_waiting_for_the_user_has_no_deadline_while_the_process_lives() -> None:
    verdict, t = run_wait([(1, "started"), (2, "waiting_for_user"), (900, "starting_ui"), (905, "ui_up")], limit=1000)
    assert verdict.healthy and t >= 905


def test_a_dead_process_is_unhealthy_at_once_even_while_waiting_for_the_user() -> None:
    verdict, t = run_wait([(1, "started"), (2, "waiting_for_user")], alive=set())
    assert not verdict.healthy and "quit" in verdict.reason and t < 3


def test_the_old_processs_own_health_is_ignored() -> None:
    verdict, _ = run_wait([(1, "ui_up")], alive={7})
    assert verdict.healthy
    clock = {"now": 0.0}
    v = health.wait_healthy(lambda: {"version": "2.0", "pid": 1, "phase": "ui_up", "t": 0}, "2.0", 1,
                            lambda pid: True, lambda: clock["now"], lambda s: clock.__setitem__("now", clock["now"] + s))
    assert not v.healthy                                                     # (pid 1 is us: not the new process)


def test_health_writes_never_go_back_from_ui_up(tmp_path: Path) -> None:
    hh = health.Health(tmp_path / "updates" / "health.json", "2.0")
    hh.write("started")
    hh.write("ui_up")
    hh.write("starting_ui")
    doc = health.read_health(tmp_path / "updates" / "health.json")
    assert doc and doc["phase"] == "ui_up" and doc["pid"] == os.getpid() and doc["version"] == "2.0"


def test_an_unreadable_health_file_is_none(tmp_path: Path) -> None:
    (tmp_path / "h").write_text('{"phase": "bogus"}')
    assert health.read_health(tmp_path / "h") is None and health.read_health(tmp_path / "none") is None


# ------------------------------------------------------------------ bundle helpers
def test_info_checks(tmp_path: Path) -> None:
    app = make_bundle(tmp_path / "A.app", "1.2")
    assert bundle.check_info(app, "io.test.pixelcat", "1.2").version == "1.2"
    with pytest.raises(bundle.BundleError):
        bundle.check_info(app, "other", "1.2")
    with pytest.raises(bundle.BundleError):
        bundle.check_info(tmp_path / "missing.app", "io.test.pixelcat", "1.2")


def test_a_dmg_must_hold_exactly_one_app(tmp_path: Path) -> None:
    make_bundle(tmp_path / "A.app", "1")
    assert bundle.app_in(tmp_path).name == "A.app"
    make_bundle(tmp_path / "B.app", "1")
    with pytest.raises(bundle.BundleError):
        bundle.app_in(tmp_path)


def test_translocation_and_install_locations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert bundle.is_translocated(Path("/private/var/folders/x/AppTranslocation/ABC/d/Pixel Cat.app"))
    assert not bundle.in_install_location(Path("/private/var/folders/x/AppTranslocation/ABC/d/Pixel Cat.app"), False)
    assert bundle.in_install_location(Path("/Applications/Pixel Cat.app"), False)
    assert bundle.in_install_location(Path.home() / "Applications" / "Pixel Cat.app", False)
    assert not bundle.in_install_location(Path("/Volumes/Pixel Cat/Pixel Cat.app"), False)
    assert not bundle.in_install_location(Path("/Applications/Sub/Pixel Cat.app"), False)
    test_dir = tmp_path / "Apps"
    test_dir.mkdir()
    monkeypatch.setenv(bundle.DEV_INSTALL_ENV, str(test_dir))
    assert bundle.in_install_location(test_dir / "Pixel Cat Dev.app", True)
    assert not bundle.in_install_location(test_dir / "Pixel Cat.app", False)      # only the dev id honours it


def test_the_quarantine_strip_is_a_recursive_delete_of_that_attribute_only(w: World) -> None:
    bundle.strip_quarantine(w.install)
    assert w.tools.calls[-1] == ["/usr/bin/xattr", "-dr", "com.apple.quarantine", str(w.install)]


def test_own_bundle_is_found_only_inside_an_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import sys

    assert bundle.own_bundle() is None                                       # a source run
    exe = make_bundle(tmp_path / "X.app", "1") / "Contents" / "MacOS" / "PixelCat"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    assert bundle.own_bundle() == (tmp_path / "X.app").resolve()
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python"))
    assert bundle.own_bundle() is None


def test_move_falls_back_to_ditto_across_volumes(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    src, dst = make_bundle(w.tmp / "s.app", "1"), w.tmp / "d.app"

    def exdev(a: Any, b: Any) -> None:
        raise OSError(18, "cross-device")
    monkeypatch.setattr(os, "rename", exdev)
    bundle.move(src, dst)
    assert marker(dst) == "1" and not src.exists() and "ditto" in w.tools.events


# ---------------------------------------------------------------- the dev channel's environment for the new instance
ENV = {"PIXELCAT_TEST_KEYCHAIN": "/k.keychain-db", "PIXELCAT_NO_PROMPTS": "1", "QT_QPA_PLATFORM": "offscreen",
       "PIXELCAT_UPDATE_FEED": "http://127.0.0.1:1/feed.json", "HOME": "/h", "SECRET": "x"}


def test_only_the_dev_channel_forwards_its_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    assert install.forwarded_env(False, ENV) == []
    dev = install.forwarded_env(True, ENV)
    assert dev[::2] == ["--env"] * 4 and sorted(dev[1::2]) == sorted(
        f"{k}={ENV[k]}" for k in ("PIXELCAT_TEST_KEYCHAIN", "PIXELCAT_NO_PROMPTS", "QT_QPA_PLATFORM",
                                  "PIXELCAT_UPDATE_FEED"))   # nothing else (HOME, SECRET ...)
    assert install.forwarded_env(True, {}) == []

    calls: list[list[str]] = []
    monkeypatch.setattr(_objc, "run", lambda argv, timeout, **kw: calls.append(argv) or
                        __import__("subprocess").CompletedProcess(argv, 0, "", ""))
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    install.Host(dev=True).open_app(Path("/x/Pixel Cat.app"))
    install.Host(dev=False).open_app(Path("/x/Pixel Cat.app"))
    assert calls[0][:2] == [install.OPEN, "-n"] and "--env" in calls[0] and calls[0][-1] == "/x/Pixel Cat.app"
    assert calls[1] == [install.OPEN, "-n", "/x/Pixel Cat.app"]
