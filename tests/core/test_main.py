"""main.py: which part of the program the command line starts (without starting it)."""
from __future__ import annotations

import sys
import types

import pytest

from fakes.platform import FakePlatform
from pixelcat import bootstrap, logsetup
from pixelcat.adapters.windows import installer


@pytest.fixture
def app_main(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    """main.main() with logging, DPI awareness and the installer entry points faked."""
    import main

    calls: list = []
    platform = FakePlatform()
    monkeypatch.setattr(logsetup, "setup_logging", lambda debug=False: calls.append(("logging", debug)))
    monkeypatch.setattr(bootstrap, "build_platform", lambda *a, **k: platform)
    platform.display.answers("set_dpi_awareness", lambda: calls.append(("dpi",)))
    platform.system.answers("message_box", lambda text, *a, **k: calls.append(("message", text)))
    platform.system.returns("acquire_single_instance", False)
    platform.installer.answers("is_setup_name", installer.is_setup_name)     # the real name check
    platform.installer.answers("run_quiet", lambda args: calls.append(("quiet", args)) or 7)
    platform.installer.answers("run_window", lambda mode: calls.append(("window", mode)) or 8)
    monkeypatch.delattr(sys, "frozen", raising=False)

    def run(*argv: str, frozen: bool = False, exe: str = "PixelCat.exe") -> int:
        monkeypatch.setattr(sys, "argv", ["main.py", *argv])
        monkeypatch.setattr(sys, "executable", exe)
        if frozen:
            monkeypatch.setattr(sys, "frozen", True, raising=False)
        return main.main()

    return types.SimpleNamespace(run=run, calls=calls, platform=platform)


def test_installer_needs_the_built_exe(app_main, capsys: pytest.CaptureFixture) -> None:  # type: ignore[no-untyped-def]
    assert app_main.run("--install") == 1
    assert capsys.readouterr().out == \
        "The installer works with the built exe: run  python build.py  and then dist\\PixelCat-Setup.exe\n"
    assert app_main.calls == [("logging", False), ("dpi",)]


@pytest.mark.parametrize("argv", [["--install"], ["--uninstall", "--quiet"]])
def test_on_a_mac_from_source_the_build_hint_says_how_to_get_the_app(monkeypatch, capsys, argv: list[str]) -> None:  # type: ignore[no-untyped-def]
    import main
    from pixelcat.adapters.macos import storage
    from pixelcat.adapters.macos.profile import MAC

    platform = FakePlatform(profile=MAC, installer=storage.MacInstaller())
    monkeypatch.setattr(logsetup, "setup_logging", lambda debug=False: None)
    monkeypatch.setattr(bootstrap, "build_platform", lambda *a, **k: platform)
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(sys, "argv", ["main.py", *argv])
    assert main.main() == 1
    assert capsys.readouterr().out == MAC.build_hint + "\n" and "build_mac.py --dev" in MAC.build_hint
    assert platform.system.calls == []


def test_quiet_install_options_reach_the_installer(app_main) -> None:  # type: ignore[no-untyped-def]
    assert app_main.run("--install", "--quiet", "--no-desktop-shortcut", "--with-ai", "--launch", frozen=True) == 7
    ((kind, args),) = [c for c in app_main.calls if c[0] == "quiet"]
    assert (args.install, args.quiet, args.no_desktop_shortcut, args.with_ai, args.launch, args.uninstall) == \
        (True, True, True, True, True, False)


def test_quiet_uninstall(app_main) -> None:  # type: ignore[no-untyped-def]
    assert app_main.run("--uninstall", "--quiet", "--delete-data", "--debug", frozen=True) == 7
    args = app_main.calls[-1][1]
    assert args.uninstall and args.delete_data
    assert app_main.calls[0] == ("logging", True)


@pytest.mark.parametrize("argv, exe, mode", [
    (["--uninstall"], "PixelCat.exe", "uninstall"),
    (["--install"], "PixelCat.exe", "install"),
    ([], r"C:\Users\me\Downloads\PixelCat-Setup (2).exe", "install"),
])
def test_installer_window(app_main, argv: list[str], exe: str, mode: str) -> None:  # type: ignore[no-untyped-def]
    assert app_main.run(*argv, frozen=True, exe=exe) == 8
    assert app_main.calls[-1] == ("window", mode)
    assert app_main.platform.system.calls == []     # the installer never takes the single-instance guard


def test_a_second_cat_only_says_so(app_main) -> None:  # type: ignore[no-untyped-def]
    assert app_main.run() == 0
    assert app_main.calls[-1][0] == "message" and "already running" in app_main.calls[-1][1]


# ---- the start of the real app: the platform's self-update steps around it (the app itself is a fake) -------------
@pytest.fixture
def started_app(monkeypatch: pytest.MonkeyPatch, qapp, isolated_dirs):  # type: ignore[no-untyped-def]
    """main.main() up to the event loop: no real windows; ``events`` lists what happened, in order."""
    import main
    from PySide6.QtWidgets import QApplication

    from fakes.updates import FakeSelfUpdate
    from pixelcat.app import updates as app_updates

    events: list = []
    updates = FakeSelfUpdate()
    platform = FakePlatform(updates=updates)
    platform.system.returns("acquire_single_instance", True)
    updates.start_ui = None
    original = updates.prepare_start

    def prepare(ui):  # type: ignore[no-untyped-def]
        events.append("prepare_start")
        updates.start_ui = ui
        return original(ui)
    updates.prepare_start = prepare                     # type: ignore[method-assign]
    updates.started = lambda: events.append("started")  # type: ignore[method-assign]

    class FakeApp:
        def __init__(self, qapp_, cfg, saved, **kw) -> None:  # type: ignore[no-untyped-def]
            events.append("app made")
            self.saved = saved
            events.append(("saved", saved))

        def start(self, warm_model: bool = False) -> None:
            events.append("app start")

    proxy = types.SimpleNamespace(setApplicationName=lambda n: None, setQuitOnLastWindowClosed=lambda b: None,
                                  screens=lambda: [], exec=lambda: 0)
    monkeypatch.setattr(logsetup, "setup_logging", lambda debug=False: None)
    state = types.SimpleNamespace(run=main.main, events=events, updates=updates, platform=platform)
    monkeypatch.setattr(bootstrap, "build_platform", lambda *a, **k: state.platform)
    monkeypatch.setattr(bootstrap, "build_providers", lambda: {})
    real_app = QApplication

    class FakeQApplication:                              # (pytest-qt still asks the class for its instance)
        instance = staticmethod(real_app.instance)

        def __new__(cls, argv):  # type: ignore[no-untyped-def]
            return proxy
    monkeypatch.setattr("PySide6.QtWidgets.QApplication", FakeQApplication)
    monkeypatch.setattr("pixelcat.app.PixelCatApp", FakeApp)
    monkeypatch.setattr(app_updates.QtDialogs, "info", lambda self, text: events.append(("info", text)))
    monkeypatch.setattr(app_updates.QtDialogs, "ask", lambda self, text, choices: events.append(("ask", choices)) or choices[-1])
    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.delattr(sys, "frozen", raising=False)
    return state


def test_the_platform_sets_up_before_the_save_is_read_and_is_told_when_the_ui_is_up(started_app) -> None:  # type: ignore[no-untyped-def]
    from pixelcat.domain.updates import StartResult

    started_app.updates.start_result = StartResult("continue", "Pixel Cat was updated to 2.0.")
    assert started_app.run() == 0
    kinds = [e if isinstance(e, str) else e[0] for e in started_app.events]
    assert kinds == ["prepare_start", "app made", "saved", "app start", "started", "info"]
    assert started_app.events[-1] == ("info", "Pixel Cat was updated to 2.0.")


def test_a_platform_that_says_exit_ends_the_start_before_anything_is_loaded(started_app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pixelcat import persistence
    from pixelcat.domain.updates import StartResult

    started_app.updates.start_result = StartResult("exit")
    monkeypatch.setattr(persistence, "load_state", lambda *a, **k: pytest.fail("the save was read"))
    assert started_app.run() == 0
    assert started_app.events == ["prepare_start"]


def test_the_message_of_an_exit_at_start_is_shown(started_app) -> None:  # type: ignore[no-untyped-def]
    from pixelcat.domain.updates import StartResult

    started_app.updates.start_result = StartResult("exit", "Pixel Cat's files were changed.")
    assert started_app.run() == 0
    assert ("info", "Pixel Cat's files were changed.") in started_app.events


def test_a_platform_without_self_update_starts_as_always(started_app) -> None:  # type: ignore[no-untyped-def]
    import dataclasses

    from pixelcat.ports import NO_UPDATES

    started_app.platform = dataclasses.replace(started_app.platform, updates=NO_UPDATES)
    assert started_app.run() == 0
    assert [e if isinstance(e, str) else e[0] for e in started_app.events] == ["app made", "saved", "app start"]


def test_a_save_with_no_key_is_offered_a_fresh_start_before_the_app_is_made(started_app) -> None:  # type: ignore[no-untyped-def]
    from pixelcat import paths, persistence
    from pixelcat.domain.secrets import KeyMissing

    (paths.data_dir() / "save.dat").write_bytes(b"PXCAT1W\n" + b"x" * 40)
    started_app.platform.secrets.answers("unprotect", lambda blob: (_ for _ in ()).throw(KeyMissing("no key")))
    assert started_app.run() == 0
    assert ("ask", ["Not now", "Start fresh"]) in started_app.events
    assert [c for c in started_app.updates.calls if c[0] == "user_wait"] == [("user_wait", True), ("user_wait", False)]
    assert not (paths.data_dir() / "save.dat").exists()                     # moved aside: "Start fresh" was chosen
    assert any(p.name.startswith("unreadable-") for p in paths.data_dir().iterdir())
    assert persistence.last_load == "unreadable"


# ---- what main loads before Qt (a fresh interpreter, the real Windows adapter; the test shim off Windows) ----------

# main sets the DPI awareness, runs the quiet installer and lets a second copy exit before Qt or the heavy
# desktop modules are loaded (Qt would otherwise pick its own DPI awareness first).
_STARTUP_PROBE = """
import json, sys
if sys.platform != "win32":
    import winshim
    winshim.install()
from pixelcat import bootstrap, logsetup
case = sys.argv[1]
if case == "dpi":
    platform = bootstrap.build_platform("win32")
    platform.display.set_dpi_awareness()
    rc = None
else:
    import main
    from pixelcat.adapters.windows import installer, system, win32   # (main loads the installer anyway)
    build = bootstrap.build_platform
    bootstrap.build_platform = lambda *a, **k: build("win32")
    logsetup.setup_logging = lambda debug=False: None
    installer.run_quiet = lambda args: 7                     # (the real one would install)
    system.acquire_single_instance = lambda: False           # another cat runs
    win32.message_box = lambda text, title="Pixel Cat": None
    sys.frozen = True
    sys.argv = ["main.py"] + (["--install", "--quiet"] if case == "quiet" else [])
    rc = main.main()
print("@@probe" + json.dumps({"rc": rc, "qt": sorted(m for m in sys.modules if m.split(".")[0] == "PySide6"),
                              "adapters": sorted(m.rsplit(".", 1)[1] for m in sys.modules
                                                 if m.startswith("pixelcat.adapters.windows."))}))
"""


def _startup(case: str) -> dict:
    import json
    import os
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(root), str(root / "tests")])}
    res = subprocess.run([sys.executable, "-c", _STARTUP_PROBE, case], cwd=root, capture_output=True, text=True,
                         timeout=120, env=env)
    lines = [line for line in res.stdout.splitlines() if line.startswith("@@probe")]
    assert lines, res.stderr
    return json.loads(lines[-1][len("@@probe"):])


@pytest.mark.parametrize("case, rc, allowed", [
    ("dpi", None, {"platform", "system", "win32"}),
    ("quiet", 7, {"platform", "system", "win32", "installer", "elevation", "known_folders"}),
    ("second", 0, {"platform", "system", "win32", "installer", "elevation", "known_folders"}),
], ids=["dpi-awareness", "quiet-install", "second-instance"])
def test_main_does_not_load_qt_or_the_desktop_modules_before_it_needs_them(case: str, rc, allowed: set) -> None:  # type: ignore[no-untyped-def]
    res = _startup(case)
    assert res["rc"] == rc
    assert res["qt"] == []
    assert set(res["adapters"]) <= allowed, sorted(set(res["adapters"]) - allowed)
