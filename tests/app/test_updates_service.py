"""The self-update service: schedule, checks, the install flow with its save pause, quit deferral, uninstall, and
the menu items (fakes for the port, the dialogs and the network; real worker threads)."""
from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fakes.secrets import FakeDpapi
from fakes.updates import DMG_URL, FEED_URL, FakeNet, FakeSelfUpdate, other_key, pub_b64, throwaway_key
from pixelcat import savegate
from pixelcat.app import updates as svc
from pixelcat.app.updates import CHECK_EVERY_MS, FIRST_CHECK_MS, QtDialogs, UpdateService
from pixelcat.chats import ChatStore, new_id
from pixelcat.domain.secrets import SecretStoreUnavailable
from pixelcat.domain.updates import InstallResult, Release, UninstallResult
from pixelcat.llm.external import Credentials
from pixelcat.updates import failed

PUB = pub_b64(throwaway_key())
DMG = b"disk image bytes" * 64


class FakeDialogs:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.offers: list[tuple[str, str]] = []
        self.install = True
        self.uninstall = (True, True)
        self.answer = "ok"
        self.log: list[str] = []

    def progress(self, text: str) -> None:
        self.log.append(f"progress: {text}")

    def info(self, text: str) -> None:
        self.infos.append(text)

    def ask(self, text: str, choices: list[str]) -> str:
        return self.answer

    def done(self) -> None:
        self.log.append("done")

    def ask_install(self, release: Release, current: str, warning: str = "") -> bool:
        self.offers.append((release.version, warning))
        return self.install

    def confirm_uninstall(self) -> tuple[bool, bool]:
        return self.uninstall


class Rig(SimpleNamespace):
    pass


@pytest.fixture(autouse=True)
def saves_resumed():  # type: ignore[no-untyped-def]
    yield
    while savegate.paused():
        savegate.resume()


@pytest.fixture
def rig(qapp, isolated_dirs, qtbot, monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.delenv("PIXELCAT_UPDATE_FEED", raising=False)
    net = FakeNet()
    net.publish(DMG)
    port = FakeSelfUpdate()
    dialogs = FakeDialogs()
    events: list[str] = []
    export_to: list[Path] = []
    r = Rig(net=net, port=port, dialogs=dialogs, events=events, exports=export_to, export_path=Path("/x/p.pixelcat"),
            exit_codes=[], qtbot=qtbot)

    def flush() -> None:
        events.append("flush")

    def quit_app() -> None:
        events.append("quit")

    r.service = UpdateService(
        port, dialogs, flush_save=flush, quit_app=quit_app, choose_export_path=lambda: r.export_path,
        export_to=lambda p: (events.append("export"), export_to.append(p)), hard_exit=r.exit_codes.append,
        config_feed_url=lambda: FEED_URL, get=net, key=lambda: PUB, os_version=lambda: "15.1")
    yield r
    r.service.shutdown()


def settle(r: Rig, what: str = "service idle") -> None:
    r.qtbot.waitUntil(lambda: not r.service.checking and not r.service.installing, timeout=5000)


# ---------------------------------------------------------------- schedule
def test_an_unsupported_platform_does_nothing(rig) -> None:  # type: ignore[no-untyped-def]
    rig.port._supported = False
    rig.service.start()
    assert not rig.service.timer.isActive() and rig.service.menu_items() == []
    rig.service.check(manual=True)
    assert rig.net.requested == [] and rig.dialogs.infos == []


def test_the_first_check_comes_after_60_seconds_then_every_24_hours(rig) -> None:  # type: ignore[no-untyped-def]
    rig.dialogs.install = False
    rig.service.start()
    assert rig.service.timer.isActive() and rig.service.timer.interval() == FIRST_CHECK_MS == 60_000
    assert rig.net.requested == []
    rig.service._on_timer()                                    # the timer fires
    assert rig.service.timer.interval() == CHECK_EVERY_MS == 24 * 3600 * 1000 and rig.service.timer.isActive()
    settle(rig)
    assert rig.net.requested[:2] == [FEED_URL, FEED_URL + ".sig"]
    assert rig.dialogs.offers == [("2.0", "")]


def test_a_quit_stops_the_timer_and_later_steps(rig) -> None:  # type: ignore[no-untyped-def]
    rig.service.start()
    rig.service.shutdown()
    assert not rig.service.timer.isActive()
    rig.service.check(manual=True)
    assert rig.net.requested == []


# ---------------------------------------------------------------- manual / automatic check results
def test_a_manual_check_says_up_to_date(rig) -> None:  # type: ignore[no-untyped-def]
    rig.port.version = "2.0.0"
    rig.service.check_now()
    settle(rig)
    rig.qtbot.waitUntil(lambda: bool(rig.dialogs.infos))
    assert "up to date" in rig.dialogs.infos[0] and "2.0.0" in rig.dialogs.infos[0]
    assert rig.dialogs.offers == []


def test_an_automatic_check_stays_quiet_when_up_to_date_or_offline(rig) -> None:  # type: ignore[no-untyped-def]
    rig.port.version = "2.0"
    rig.service.check(manual=False)
    settle(rig)
    rig.net.files.clear()
    rig.service.check(manual=False)
    settle(rig)
    assert rig.dialogs.infos == [] and rig.dialogs.offers == []


def test_a_manual_check_tells_why_it_is_blocked_or_off(rig) -> None:  # type: ignore[no-untyped-def]
    rig.port.blocked = "Pixel Cat isn't in the Applications folder."
    rig.service.check_now()
    assert rig.dialogs.infos == ["Pixel Cat isn't in the Applications folder."] and rig.net.requested == []
    rig.port.blocked = None
    rig.service._key = lambda: None
    rig.service.check_now()
    assert "off" in rig.dialogs.infos[-1] and rig.net.requested == []


def test_errors_are_told_on_a_manual_check_only(rig) -> None:  # type: ignore[no-untyped-def]
    rig.net.files.clear()
    rig.service.check_now()
    rig.qtbot.waitUntil(lambda: bool(rig.dialogs.infos))
    assert "reach" in rig.dialogs.infos[0]
    rig.net.publish(DMG, key=other_key())                      # signed by the wrong key
    rig.dialogs.infos.clear()
    rig.service.check_now()
    rig.qtbot.waitUntil(lambda: bool(rig.dialogs.infos))
    assert "isn't signed" in rig.dialogs.infos[0] and rig.dialogs.offers == []


def test_no_build_for_this_arch_and_too_old_macos(rig) -> None:  # type: ignore[no-untyped-def]
    rig.port.arch = lambda: "x86_64"
    rig.service.check_now()
    rig.qtbot.waitUntil(lambda: bool(rig.dialogs.infos))
    assert "isn't available for this Mac" in rig.dialogs.infos[0]
    rig.port.arch = lambda: "arm64"
    rig.service._os_version = lambda: "13.6"
    rig.service.check_now()
    rig.qtbot.waitUntil(lambda: len(rig.dialogs.infos) == 2)
    assert "needs macOS 14.0" in rig.dialogs.infos[1] and rig.dialogs.offers == []


def test_failed_versions_are_skipped_automatically_but_offered_with_a_warning_by_hand(rig) -> None:  # type: ignore[no-untyped-def]
    failed.remember("2.0")
    rig.dialogs.install = False
    rig.service.check(manual=False)
    settle(rig)
    assert rig.dialogs.offers == []
    rig.service.check_now()
    settle(rig)
    assert len(rig.dialogs.offers) == 1 and "didn't work" in rig.dialogs.offers[0][1]


def test_later_downloads_nothing(rig) -> None:  # type: ignore[no-untyped-def]
    rig.dialogs.install = False
    rig.service.check_now()
    settle(rig)
    assert DMG_URL not in rig.net.requested and rig.port.calls == [] and not savegate.paused()


# ---------------------------------------------------------------- installing
def test_yes_downloads_verifies_flushes_pauses_saves_installs_and_quits(rig) -> None:  # type: ignore[no-untyped-def]
    seen: dict[str, Any] = {}
    rig.port.during_install = lambda: seen.update(paused=savegate.paused(), events=list(rig.events))
    rig.service.check_now()
    rig.qtbot.waitUntil(lambda: "quit" in rig.events, timeout=5000)
    assert rig.port.calls == [("install", "2.0")] and rig.port.installed_dmg_bytes == DMG
    assert seen["paused"] and seen["events"] == ["flush"]          # the save was flushed, then paused
    assert rig.events == ["flush", "quit"] and savegate.paused()   # quit without saving: still paused
    assert any("Downloading" in line for line in rig.dialogs.log)


def test_a_tampered_download_never_reaches_the_port(rig) -> None:  # type: ignore[no-untyped-def]
    rig.net.serve(DMG_URL, DMG[:-1] + b"X")
    rig.service.check_now()
    rig.qtbot.waitUntil(lambda: any("promised" in i for i in rig.dialogs.infos), timeout=5000)
    assert rig.port.calls == [] and not savegate.paused() and rig.events == []


def test_a_rollback_resumes_saves_remembers_the_version_and_tells(rig) -> None:  # type: ignore[no-untyped-def]
    rig.port.install_result = InstallResult("rolled_back", "The new version didn't start; you're back on 1.0.")
    rig.service.check_now()
    rig.qtbot.waitUntil(lambda: bool(rig.dialogs.infos), timeout=5000)
    assert rig.dialogs.infos == ["The new version didn't start; you're back on 1.0."]
    assert not savegate.paused() and "quit" not in rig.events and failed.is_failed("2.0")
    assert not rig.service.installing


@pytest.mark.parametrize("status, remembered", [("failed", False), ("cancelled", False)])
def test_a_failed_or_cancelled_install_resumes_saves(rig, status: str, remembered: bool) -> None:  # type: ignore[no-untyped-def]
    rig.port.install_result = InstallResult(status, "nope")  # type: ignore[arg-type]
    rig.service.check_now()
    settle(rig)
    rig.qtbot.waitUntil(lambda: not savegate.paused() and not rig.service.installing, timeout=5000)
    assert failed.is_failed("2.0") is remembered and "quit" not in rig.events
    assert rig.dialogs.infos == (["nope"] if status == "failed" else [])


def test_a_crashing_install_counts_as_failed(rig) -> None:  # type: ignore[no-untyped-def]
    def boom() -> None:
        raise RuntimeError("boom")
    rig.port.during_install = boom
    rig.service.check_now()
    rig.qtbot.waitUntil(lambda: bool(rig.dialogs.infos), timeout=5000)
    assert not savegate.paused() and "quit" not in rig.events


def test_quit_is_deferred_while_installing_and_happens_after_a_rollback(rig) -> None:  # type: ignore[no-untyped-def]
    release, gate = threading.Event(), threading.Event()
    rig.port.install_result = InstallResult("rolled_back", "back")
    rig.port.during_install = lambda: (release.set(), gate.wait(5))
    assert rig.service.defer_quit() is False                       # nothing running: quit at once
    rig.service.check_now()
    rig.qtbot.waitUntil(release.is_set, timeout=5000)
    assert rig.service.installing and rig.service.defer_quit() is True and "quit" not in rig.events
    rig.service.check(manual=True)                                  # busy: no second check
    assert "busy" in rig.dialogs.infos[-1]
    gate.set()
    rig.qtbot.waitUntil(lambda: "quit" in rig.events, timeout=5000)
    assert not savegate.paused()


def test_the_worker_ui_carries_progress_and_questions_to_the_gui_thread(rig) -> None:  # type: ignore[no-untyped-def]
    ui = svc._WorkerUI(rig.service._bridge, rig.dialogs)
    answers: list[str] = []
    rig.dialogs.answer = "Keep"
    t = threading.Thread(target=lambda: (ui.progress("p"), ui.info("i"), answers.append(ui.ask("q?", ["Keep", "Drop"]))))
    t.start()
    rig.qtbot.waitUntil(lambda: bool(answers), timeout=5000)
    t.join()
    assert answers == ["Keep"] and rig.dialogs.log == ["progress: p"] and rig.dialogs.infos == ["i"]


# ---------------------------------------------------------------- uninstall
def test_uninstall_keeps_progress_then_exits_without_saving(rig) -> None:  # type: ignore[no-untyped-def]
    rig.service.uninstall()
    rig.qtbot.waitUntil(lambda: rig.exit_codes == [0], timeout=5000)
    assert rig.events == ["flush", "export"] and rig.exports == [rig.export_path]
    assert rig.port.calls == [("uninstall", rig.export_path)] and savegate.paused()


def test_uninstall_without_keeping_progress(rig) -> None:  # type: ignore[no-untyped-def]
    rig.dialogs.uninstall = (True, False)
    rig.service.uninstall()
    rig.qtbot.waitUntil(lambda: rig.exit_codes == [0], timeout=5000)
    assert rig.port.calls == [("uninstall", None)] and rig.exports == []


def test_uninstall_can_be_cancelled(rig) -> None:  # type: ignore[no-untyped-def]
    rig.dialogs.uninstall = (False, True)
    rig.service.uninstall()
    assert rig.port.calls == [] and rig.events == [] and not savegate.paused()


def test_uninstall_stops_when_the_progress_file_isnt_written(rig) -> None:  # type: ignore[no-untyped-def]
    rig.export_path = None
    rig.service.uninstall()
    assert rig.port.calls == [] and not savegate.paused() and rig.dialogs.infos
    rig.export_path = Path("/x/p.pixelcat")
    rig.service._export_to = lambda p: (_ for _ in ()).throw(OSError("disk full"))
    rig.service.uninstall()
    assert rig.port.calls == [] and not savegate.paused() and len(rig.dialogs.infos) == 2


def test_an_uninstall_that_changed_nothing_resumes_saves_and_stays_running(rig) -> None:  # type: ignore[no-untyped-def]
    rig.port.uninstall_result = UninstallResult(False, "Couldn't reset the permissions.", nothing_done=True)
    rig.service.uninstall()
    rig.qtbot.waitUntil(lambda: bool(rig.dialogs.infos), timeout=5000)
    assert rig.dialogs.infos == ["Couldn't reset the permissions."] and rig.exit_codes == [] and not savegate.paused()


def test_an_uninstall_that_failed_part_way_never_saves_again(rig) -> None:  # type: ignore[no-untyped-def]
    rig.port.uninstall_result = UninstallResult(False, "The Keychain item couldn't be removed.")
    rig.service.uninstall()
    rig.qtbot.waitUntil(lambda: rig.exit_codes == [0], timeout=5000)
    assert rig.dialogs.infos == ["The Keychain item couldn't be removed."] and savegate.paused()


# ---------------------------------------------------------------- the paused saves
def test_chats_and_keys_are_not_written_while_paused(isolated_dirs) -> None:  # type: ignore[no-untyped-def]
    dpapi = FakeDpapi()
    store, creds = ChatStore(secrets=dpapi), Credentials(secrets=dpapi)
    savegate.pause()
    try:
        with pytest.raises(SecretStoreUnavailable):
            store.save({"id": new_id(), "history": [], "msgs": []})
        with pytest.raises(SecretStoreUnavailable):
            creds.set("x_key", "secret")
        assert not store.locked and not creds.locked          # (temporary: not the locked-for-the-run state)
    finally:
        savegate.resume()
    creds.set("x_key", "secret")
    assert creds.get("x_key") == "secret"


# ---------------------------------------------------------------- dialogs without prompts
def test_without_prompts_questions_get_their_first_safe_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    dialogs = QtDialogs()
    assert svc.no_prompts()
    assert dialogs.ask("q", ["Not now", "Start fresh"]) == "Not now"
    assert dialogs.ask_install(Release("2.0"), "1.0") is False
    assert dialogs.confirm_uninstall() == (False, True)
    dialogs.progress("x")
    dialogs.info("y")
    assert dialogs._window is None


# ---------------------------------------------------------------- the menu
def test_menu_items_only_when_the_platform_updates_itself(rig) -> None:  # type: ignore[no-untyped-def]
    assert [i.key for i in rig.service.menu_items()] == ["check_updates", "uninstall"]
    assert [i.label for i in rig.service.menu_items()] == ["Check for updates...", "Uninstall Pixel Cat..."]
    rig.port._supported = False
    assert rig.service.menu_items() == []


def test_the_settings_menu_gains_the_items_only_when_supported(qapp, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pixelcat.app.menus import Menus
    from pixelcat.settings import Config
    from pixelcat.persistence import SavedState
    from pixelcat.ui.menu import MenuItem

    x = SimpleNamespace()
    monkeypatch.setattr(Menus, "_game_items", lambda self: [])
    monkeypatch.setattr(Menus, "_cosmetic_items", lambda self: [])

    def settings(extra) -> list[str]:  # type: ignore[no-untyped-def]
        menus = Menus(SavedState(), Config(), SimpleNamespace(paused=False), x, x, x, x, None, x, x, x,
                      SimpleNamespace(external_menu=lambda: MenuItem("ext", "External")),
                      SimpleNamespace(model_items=lambda *a: []), SimpleNamespace(enabled=lambda: False),
                      save=lambda: None, chat=lambda: None, quiet=lambda: False, renamed=lambda: None,
                      extra_settings=extra)
        return [c.key for i in menus.menu_items() if i.key == "settings" for c in i.children]

    port = FakeSelfUpdate(supported=False)
    service = UpdateService(port, FakeDialogs(), flush_save=lambda: None, quit_app=lambda: None,
                            choose_export_path=lambda: None, export_to=lambda p: None)
    plain = settings(lambda: [])
    assert "autostart" in plain and "check_updates" not in plain
    assert settings(service.menu_items) == plain                       # unsupported: exactly as before
    port._supported = True
    assert settings(service.menu_items) == plain + ["check_updates", "uninstall"]


def test_the_test_hooks_work_in_dev_builds_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from pixelcat.app import updates as app_updates
    from pixelcat.updates import buildinfo

    monkeypatch.setenv(app_updates.CHECK_DELAY, "2")
    monkeypatch.setenv(app_updates.E2E_AUTO_INSTALL, "1")
    monkeypatch.setattr(buildinfo, "_cache", {"channel": "release"})
    assert (app_updates.first_check_ms(), app_updates.check_every_ms(), app_updates.auto_install()) == \
        (FIRST_CHECK_MS, CHECK_EVERY_MS, False)
    monkeypatch.setattr(buildinfo, "_cache", {"channel": "dev"})
    assert (app_updates.first_check_ms(), app_updates.check_every_ms(), app_updates.auto_install()) == \
        (2000, 2000, True)
