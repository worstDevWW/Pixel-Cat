"""What MacSelfUpdate does at every start: integrity, location, first run, a pending update; and the port's other
answers (fake tools, fake Security)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from adapters.macos.sufakes import SHA1, FakeCode, marker
from adapters.macos.test_selfupdate_install import OWN, Ui, World
from pixelcat.adapters.macos.selfupdate import MacSelfUpdate, bundle, codesig, firstrun, handoff
from pixelcat.adapters.macos.selfupdate.layout import Context
from pixelcat.updates import failed as core_failed

ADHOC = 'cdhash H"0011"'


@pytest.fixture
def w(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    world = World(tmp_path, monkeypatch)
    monkeypatch.setattr(core_failed, "remember", world.failed.remember)
    monkeypatch.setattr(bundle, "in_install_location", lambda p, dev: p.parent == world.apps)
    return world


def selfupdate(w: World, own: str = OWN) -> MacSelfUpdate:
    w.code.own = own
    return MacSelfUpdate(w.store, ctx=w.ctx, code=w.code, host=w.fake_host.host,
                      background=lambda job: None)


def pending(w: World, kind: str = "update", socket: Path | None = None, to: str = "1.0") -> None:
    w.layout.pending.parent.mkdir(parents=True, exist_ok=True)
    w.layout.pending.write_text(json.dumps({
        "kind": kind, "from": "0.9", "to": to, "ts": 1, "old_pid": 99999999, "install_path": str(w.install),
        "backup_path": str(w.layout.backup_app(w.install)), "socket": str(socket) if socket else None}))


def phases(w: World) -> str | None:
    doc = json.loads(w.layout.health.read_text()) if w.layout.health.exists() else None
    return doc["phase"] if doc else None


def test_an_intact_local_bundle_just_starts(w: World) -> None:
    su, ui = selfupdate(w), Ui()
    result = su.prepare_start(ui)
    assert result.action == "continue" and not result.message and ui.texts == []
    assert su.blocked_reason() is None and su.supported() and su.current_version() == "1.0"
    assert not w.layout.health.exists()                                     # no pending update: no heartbeat


def test_the_search_list_is_repaired_first(w: World) -> None:
    w.tools.search_list = [w.tools.search_list[0], str(w.signer.keychain)]
    selfupdate(w).prepare_start(Ui())
    assert w.tools.search_list == w.tools.search_list[:1] and "list-keychains -s" in w.tools.events


def test_a_changed_bundle_quits_before_any_secret_is_read(w: World) -> None:
    w.code.invalid.add(str(w.install))
    w.store.export_key = lambda: pytest.fail("the key was read")             # type: ignore[method-assign]
    w.store.adopt_key = lambda k: pytest.fail("the key was written")         # type: ignore[method-assign]
    pending(w)
    result = selfupdate(w).prepare_start(Ui())
    assert result.action == "exit" and result.message == (
        "Pixel Cat's files were changed after installation. Download it again from "
        "https://github.com/worstDevWW/Pixel-Cat/releases")
    assert w.store.read_hooks is None and w.tools.signed == [] and w.fake_host.opens == []


def test_an_integrity_check_that_crashes_fails_closed(w: World) -> None:
    def broken(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise RuntimeError("Security.framework is gone")
    w.code.check_bundle = broken                                             # type: ignore[method-assign]
    w.store.export_key = lambda: pytest.fail("the key was read")             # type: ignore[method-assign]
    pending(w)
    result = selfupdate(w).prepare_start(Ui())
    assert result.action == "exit" and "changed after installation" in result.message
    assert w.store.read_hooks is None and w.fake_host.opens == []


def test_an_unsigned_bundle_counts_as_changed(w: World) -> None:
    result = selfupdate(w, own=None).prepare_start(Ui())          # type: ignore[arg-type]
    assert result.action == "exit" and "changed after installation" in result.message


def test_an_invalid_adhoc_bundle_is_never_resigned(w: World) -> None:
    w.code.invalid.add(str(w.install))
    result = selfupdate(w, ADHOC).prepare_start(Ui())
    assert result.action == "exit" and w.tools.signed == [] and not w.layout.signing.joinpath("x").exists()
    assert "ditto" not in w.tools.events


def test_a_translocated_or_misplaced_copy_asks_to_be_dragged_into_applications(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bundle, "in_install_location", lambda p, dev: False)
    ui = Ui()
    result = selfupdate(w, ADHOC).prepare_start(ui)
    assert result.action == "exit" and ui.texts == ["Drag Pixel Cat into Applications, then open it from there."]
    assert w.tools.signed == [] and "ditto" not in w.tools.events           # nothing was set up or signed


def test_the_first_run_resigns_itself_and_exits_when_the_new_copy_is_healthy(w: World) -> None:
    w.code.staged = OWN
    w.fake_host.version = "1.0"
    w.healthy_after()
    ui = Ui()
    result = selfupdate(w, ADHOC).prepare_start(ui)
    assert result.action == "exit"
    assert "Setting up Pixel Cat (one time) …" in ui.texts[0]
    assert marker(w.layout.backup_app(w.install)) == "1.0" and w.install.is_dir()
    assert json.loads(w.layout.pending.read_text())["kind"] == "resign"
    assert "xattr -dr com.apple.quarantine" in w.tools.events
    assert w.tools.events.index("xattr -dr com.apple.quarantine") < w.tools.events.index("codesign Pixel Cat.app")
    assert w.tools.search_list == w.tools.search_list[:1] and w.tools.locked
    assert not w.layout.resign_failed.exists()


def test_a_resign_that_doesnt_come_up_is_rolled_back_and_the_app_runs_on(w: World) -> None:
    w.code.staged = OWN
    result = selfupdate(w, ADHOC).prepare_start(Ui())
    assert result.action == "continue" and "can't update itself" in result.message
    assert w.tools.events.count("acquire_lock") == 1 and len(w.fake_host.opens) == 1     # no relaunch: we go on
    assert w.install.is_dir() and not w.layout.backup_app(w.install).exists()
    assert json.loads(w.layout.resign_failed.read_text())["version"] == "1.0"
    assert w.failed.versions == []                                           # (not a failed *version*)


def test_after_a_failed_setup_the_next_start_doesnt_try_again(w: World) -> None:
    w.layout.resign_failed.parent.mkdir(parents=True, exist_ok=True)
    w.layout.resign_failed.write_text('{"version": "1.0"}')
    su = selfupdate(w, ADHOC)
    result = su.prepare_start(Ui())
    assert result.action == "continue" and "ditto" not in w.tools.events and w.tools.signed == []
    assert "set up its own signature" in (su.blocked_reason() or "")
    w.layout.resign_failed.write_text('{"version": "0.9"}')                  # an older version's failure: try again
    w.code.staged = OWN
    selfupdate(w, ADHOC).prepare_start(Ui())
    assert "ditto" in w.tools.events


def test_an_unusable_identity_stops_the_setup_and_tells_the_user(w: World) -> None:
    w.signer.keychain.unlink()
    ui = Ui()
    su = selfupdate(w, ADHOC)
    result = su.prepare_start(ui)
    assert result.action == "continue" and "can't update itself" in result.message and "ditto" not in w.tools.events
    assert json.loads(w.layout.resign_failed.read_text())["kind"] == "unusable"
    assert su.blocked_reason()


def test_a_pending_update_reports_started_and_takes_the_key_from_the_old_version(w: World) -> None:
    server, why = handoff.start_server(w.install, w.store, w.code)
    assert server is not None, why
    w.code.default_peer = codesig.Peer(True, w.install)
    pending(w, socket=server.path)
    w.store.key = None
    w.store.export_key = lambda: bytes(range(32))                            # type: ignore[method-assign]
    try:
        su = selfupdate(w)
        assert su.prepare_start(Ui()).action == "continue"
    finally:
        server.stop()
    assert w.store.adopted == [bytes(range(32))] and phases(w) == "starting_ui"


def test_the_phase_says_waiting_only_around_the_keychain_read_itself(w: World) -> None:
    pending(w)                                                               # no socket: the read really happens
    su = selfupdate(w)
    su.prepare_start(Ui())
    assert phases(w) == "starting_ui" and w.store.read_hooks is not None     # (timed until the read starts)
    w.store.read_hooks[0]()                                                  # the Keychain read starts ...
    assert phases(w) == "waiting_for_user"
    w.store.read_hooks[1]()                                                  # ... and is over
    assert phases(w) == "starting_ui"


def test_a_failed_handoff_is_like_no_handoff(w: World) -> None:
    pending(w, socket=w.tmp / "no-such" / "h")
    selfupdate(w).prepare_start(Ui())
    assert phases(w) == "starting_ui" and w.store.read_hooks is not None


def test_a_question_at_start_is_no_deadline_and_only_for_a_pending_update(w: World) -> None:
    su = selfupdate(w)
    su.prepare_start(Ui())
    su.user_wait(True)
    assert not w.layout.health.exists()                                      # no update is waiting for us
    pending(w)
    su = selfupdate(w)
    su.prepare_start(Ui())
    su.user_wait(True)
    assert phases(w) == "waiting_for_user"
    su.user_wait(False)
    assert phases(w) == "starting_ui"
    su.started()
    su.user_wait(True)
    assert phases(w) == "ui_up"


def test_a_pending_file_for_another_version_or_our_own_process_is_ignored(w: World) -> None:
    pending(w, to="2.0")
    selfupdate(w).prepare_start(Ui())
    assert not w.layout.health.exists()
    pending(w)
    doc = json.loads(w.layout.pending.read_text())
    doc["old_pid"] = os.getpid()
    w.layout.pending.write_text(json.dumps(doc))
    selfupdate(w).prepare_start(Ui())
    assert not w.layout.health.exists()


def test_started_says_ui_up_finishes_the_pending_update_and_seals_the_password(w: World) -> None:
    pending(w)
    (w.layout.staging / "s-leftover" / "app").mkdir(parents=True)
    w.store.exists = True
    su = selfupdate(w)
    su.prepare_start(Ui())
    su.started()
    assert phases(w) == "ui_up" and not w.layout.pending.exists() and not any(w.layout.staging.iterdir())
    assert (w.layout.signing / "keychain-password.sealed").exists()
    assert not (w.layout.signing / "keychain-password").exists()


def test_the_password_stays_plain_until_the_key_exists(w: World) -> None:
    su = selfupdate(w)
    su.prepare_start(Ui())
    su.started()
    assert (w.layout.signing / "keychain-password").exists() and phases(w) == "ui_up"


def test_a_source_run_or_another_instance_is_unsupported_and_untouched(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    w.tools.calls.clear()
    source = MacSelfUpdate(w.store, ctx=Context(w.layout, None, "", "1.0", False), code=w.code)
    assert not source.supported() and source.blocked_reason() and source.prepare_start(Ui()).action == "continue"
    source.started()
    assert not w.layout.health.exists() and w.tools.calls == []
    monkeypatch.setenv("PIXELCAT_INSTANCE", "2")
    assert not selfupdate(w).supported()


def test_install_is_refused_while_updates_are_blocked(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bundle, "in_install_location", lambda p, dev: False)
    result = selfupdate(w).install(w.release, w.dmg(), Ui())
    assert result.status == "failed" and "Applications" in result.message and marker(w.install) == "1.0"


def test_install_through_the_port_updates(w: World) -> None:
    w.healthy_after()
    assert selfupdate(w).install(w.release, w.dmg(), Ui()).status == "relaunched"


def test_the_arch_and_version(w: World) -> None:
    su = selfupdate(w)
    assert su.arch() in ("arm64", "x86_64") and su.current_version() == "1.0"


def test_the_dev_channel_uses_the_dev_signing_name(w: World) -> None:
    su = selfupdate(w)
    assert su._parts_()[0].cn == "Pixel Cat Dev Local Signing"
    assert firstrun.INTEGRITY_MESSAGE.endswith("/releases")


def test_a_missing_signing_key_blocks_with_a_reason(w: World) -> None:
    su = selfupdate(w)
    w.signer.keychain.unlink()
    assert "signing key is gone" in (su.blocked_reason() or "")


def test_the_real_secret_store_is_wrapped_for_the_self_update(w: World) -> None:
    from pixelcat.adapters.macos import keychain
    from pixelcat.adapters.macos.selfupdate import Keys

    su = MacSelfUpdate(keychain.MacSecretStore(), ctx=w.ctx, code=w.code, host=w.fake_host.host)
    assert isinstance(su._store, Keys) and su._store.key_exists() is False
    assert selfupdate(w)._store is w.store                              # (a store that already has the methods)
