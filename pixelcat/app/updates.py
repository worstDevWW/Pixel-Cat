"""Self-update in the app (macOS bundle only; every other build has a port that isn't ``supported()`` and sees none
of this): the checks (60 s after the start, then every 24 h, and "Check for updates..."), the question, the
download and install on worker threads, the pause of every save while the data is copied and swapped, and the
"Uninstall Pixel Cat..." flow.  The platform's port does the install itself; the Qt dialogs are ``QtDialogs``.

Threads: network, signature checks and ``port.install`` run on worker threads; what they report, and every
question they ask the user (``ProgressUI.ask``), is carried to the GUI thread by ``_Bridge``.
"""
from __future__ import annotations

import logging
import os
import platform as pyplatform
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import QApplication, QCheckBox, QMessageBox, QVBoxLayout, QWidget, QLabel

from .. import savegate
from ..domain.updates import FeedError, InstallResult, Release, Version
from ..ports import SelfUpdatePort
from ..updates import buildinfo, failed, feed, keys
from ..updates.feed import UpdateError

log = logging.getLogger("pixelcat.app")

FIRST_CHECK_MS = 60_000
CHECK_EVERY_MS = 24 * 60 * 60 * 1000
NO_PROMPTS = "PIXELCAT_NO_PROMPTS"
# Dev builds only (the headless end-to-end test): accept the update question without a dialog, and run the first
# check after this many seconds instead of 60, and check again that often instead of every 24 h.
E2E_AUTO_INSTALL = "PIXELCAT_E2E_AUTO_INSTALL"
CHECK_DELAY = "PIXELCAT_UPDATE_CHECK_DELAY"


def no_prompts() -> bool:
    return os.environ.get(NO_PROMPTS, "") == "1"


def _dev_check_delay_ms() -> int | None:
    if buildinfo.is_dev():
        try:
            return max(0, int(float(os.environ[CHECK_DELAY]) * 1000))
        except (KeyError, ValueError):
            pass
    return None


def first_check_ms() -> int:
    delay = _dev_check_delay_ms()
    return FIRST_CHECK_MS if delay is None else delay


def check_every_ms() -> int:
    delay = _dev_check_delay_ms()
    return CHECK_EVERY_MS if delay is None else max(delay, 1000)


def auto_install() -> bool:
    return buildinfo.is_dev() and os.environ.get(E2E_AUTO_INSTALL, "") == "1"


def on_gui_thread() -> bool:
    app = QApplication.instance()
    return app is None or QThread.currentThread() == app.thread()


class _Bridge(QObject):
    """Runs a callable on the GUI thread (this object lives there; the slot is a method, so it is queued)."""

    call = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.call.connect(self._run)

    def _run(self, fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception:  # noqa: BLE001
            log.exception("update step failed on the GUI thread")


class ProgressWindow(QWidget):
    """A small window with one line of text ("Setting up Pixel Cat...", "Downloading 40%")."""

    def __init__(self, title: str) -> None:
        super().__init__(None, Qt.WindowType.Dialog | Qt.WindowType.WindowStaysOnTopHint)
        self.setWindowTitle(title)
        self.label = QLabel("")
        self.label.setMinimumWidth(320)
        self.label.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.addWidget(self.label)

    def show_text(self, text: str) -> None:
        self.label.setText(text)
        if not self.isVisible():
            self.show()
        QApplication.processEvents()


class QtDialogs:
    """The dialogs and the progress window, GUI thread only.  Also the ``StartUI`` of ``prepare_start``.
    With ``PIXELCAT_NO_PROMPTS=1`` nothing is shown: questions get their first (safe) answer."""

    def __init__(self, title: str = "Pixel Cat") -> None:
        self.title = title
        self._window: ProgressWindow | None = None

    # -- StartUI / ProgressUI (GUI thread)
    def progress(self, text: str) -> None:
        log.info("update: %s", text)
        if no_prompts():
            return
        if self._window is None:
            self._window = ProgressWindow(self.title)
        self._window.show_text(text)

    def info(self, text: str) -> None:
        log.info("update: %s", text)
        if no_prompts():
            return
        self.done()
        box = QMessageBox(QMessageBox.Icon.Information, "Pixel Cat", text)
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        box.exec()

    def ask(self, text: str, choices: list[str]) -> str:
        log.info("update asks: %s %s", text, choices)
        if no_prompts() or not choices:
            return choices[0] if choices else ""
        self.done()
        box = QMessageBox(QMessageBox.Icon.Question, "Pixel Cat", text)
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        buttons = [box.addButton(c, QMessageBox.ButtonRole.AcceptRole) for c in choices]
        box.setDefaultButton(buttons[0])
        box.exec()
        clicked = box.clickedButton()
        return choices[buttons.index(clicked)] if clicked in buttons else choices[0]

    def done(self) -> None:
        if self._window is not None:
            self._window.close()
            self._window = None

    # -- the service's own questions
    def ask_install(self, release: Release, current: str, warning: str = "") -> bool:
        text = (f"Pixel Cat {release.version} is available (you have {current}). Install now?\n"
                "Pixel Cat restarts; your cat and progress stay.")
        if warning:
            text = f"{warning}\n\n{text}"
        if auto_install():
            log.info("update asks: %s (the test build says yes)", text)
            return True
        if no_prompts():
            return False
        box = QMessageBox(QMessageBox.Icon.Question, "Pixel Cat update", text)
        box.setTextFormat(Qt.TextFormat.PlainText)
        if release.notes.strip():
            box.setInformativeText(release.notes.strip()[:800])
        install = box.addButton("Install", QMessageBox.ButtonRole.AcceptRole)
        later = box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(install)
        box.setEscapeButton(later)
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        box.exec()
        return box.clickedButton() is install

    def confirm_uninstall(self) -> tuple[bool, bool]:
        """(go on, keep my progress)"""
        if no_prompts():
            return False, True
        box = QMessageBox(QMessageBox.Icon.Warning, "Uninstall Pixel Cat",
                          "Uninstall Pixel Cat? This removes the app, its Keychain entries and its data from this Mac.")
        keep = QCheckBox("Keep my progress")
        keep.setChecked(True)
        box.setCheckBox(keep)
        box.setInformativeText("Your progress is saved to a file first; load it with Import progress after you "
                               "install Pixel Cat again.")
        go = box.addButton("Uninstall", QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        box.exec()
        return box.clickedButton() is go, keep.isChecked()


class _WorkerUI:
    """The port's ProgressUI from a worker thread: every call is carried to the GUI thread (``ask`` waits)."""

    def __init__(self, bridge: _Bridge, dialogs: Any) -> None:
        self._bridge = bridge
        self._dialogs = dialogs

    def progress(self, text: str) -> None:
        self._bridge.call.emit(lambda: self._dialogs.progress(text))

    def info(self, text: str) -> None:
        self._bridge.call.emit(lambda: self._dialogs.info(text))

    def ask(self, text: str, choices: list[str]) -> str:
        answer: list[str] = []
        done = threading.Event()

        def run() -> None:
            try:
                answer.append(self._dialogs.ask(text, choices))
            finally:
                done.set()
        self._bridge.call.emit(run)
        done.wait()
        return answer[0] if answer else (choices[0] if choices else "")


class UpdateService(QObject):
    """Checks for updates and installs them through ``port``; also the uninstall.

    ``dialogs``: ``QtDialogs`` (or a fake).  ``flush_save()`` writes the save and the chat now; ``quit_app()`` quits
    the app (its save is paused by then); ``choose_export_path()`` / ``export_to(path)`` are the progress export
    (None = the user cancelled); ``config_feed_url()`` is config.json's ``update_feed_url``; ``hard_exit(code)`` ends
    the process at once (after an uninstall nothing may write anything).  ``get`` is the HTTP function (tests)."""

    def __init__(self, port: SelfUpdatePort, dialogs: Any, *, flush_save: Callable[[], None],
                 quit_app: Callable[[], None], choose_export_path: Callable[[], Path | None],
                 export_to: Callable[[Path], None], config_feed_url: Callable[[], str] = lambda: "",
                 hard_exit: Callable[[int], None] = os._exit, get: Callable[..., Any] | None = None,
                 key: Callable[[], str | None] | None = None,
                 os_version: Callable[[], str] = lambda: pyplatform.mac_ver()[0],
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.port = port
        self.dialogs = dialogs
        self._flush_save = flush_save
        self._quit_app = quit_app
        self._choose_export_path = choose_export_path
        self._export_to = export_to
        self._config_feed_url = config_feed_url
        self._hard_exit = hard_exit
        self._get = get
        self._key = key or (lambda: keys.key_for_channel(buildinfo.channel()))
        self._os_version = os_version
        self._bridge = _Bridge()
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._on_timer)
        self.checking = False
        self.installing = False          # from the first byte of the data copy to the install result
        self._quit_wanted = False
        self._closed = False

    # ------------------------------------------------------------------ switching on
    def active(self) -> bool:
        return self.port.supported()

    def start(self) -> None:
        """Schedules the first check (nothing at all when this build can't update itself)."""
        if not self.active():
            return
        try:
            feed.clean_downloads()
        except OSError:
            log.debug("couldn't clean old downloads", exc_info=True)
        self.timer.start(first_check_ms())

    def shutdown(self) -> None:
        """The app is quitting: no step of an update starts any more."""
        self._closed = True
        self.timer.stop()

    def menu_items(self) -> list[Any]:
        """The Settings items for the menu: none unless this build updates itself."""
        if not self.active():
            return []
        from ..ui.menu import MenuItem

        return [MenuItem("check_updates", "Check for updates...", "arrow_down", separator_before=True),
                MenuItem("uninstall", "Uninstall Pixel Cat...", "close")]

    # ------------------------------------------------------------------ checking
    def _on_timer(self) -> None:
        self.timer.start(check_every_ms())
        self.check(manual=False)

    def check_now(self) -> None:
        """Menu -> Settings -> Check for updates..."""
        self.check(manual=True)

    def check(self, manual: bool) -> None:
        if self._closed or not self.active():
            return
        if self.installing or self.checking:
            if manual:
                self.dialogs.info("Pixel Cat is busy updating. Try again in a moment.")
            return
        blocked = self.port.blocked_reason()
        if blocked:
            log.info("update check skipped: %s", blocked)
            if manual:
                self.dialogs.info(blocked)
            return
        key = self._key()
        if not key:
            log.info("update check skipped: this build has no release key")
            if manual:
                self.dialogs.info("Updates are off in this build.")
            return
        url = feed.feed_url(self._config_feed_url())
        self.checking = True

        def work() -> Release:
            return feed.fetch_release(url, key, get=self._get)
        self._in_thread(work, lambda result: self._checked(result, manual))

    def _in_thread(self, fn: Callable[[], Any], done: Callable[[Any], None]) -> None:
        def run() -> None:
            try:
                result: Any = fn()
            except BaseException as exc:  # noqa: BLE001 - handed to done
                result = exc
            self._bridge.call.emit(lambda: done(result))
        threading.Thread(target=run, name="pixelcat-update", daemon=True).start()

    def _checked(self, result: Release | BaseException, manual: bool) -> None:
        self.checking = False
        if self._closed:
            return
        if isinstance(result, BaseException):
            log.warning("update check failed: %s", result)
            if manual:
                self.dialogs.info(str(result) if isinstance(result, UpdateError)
                                  else "Couldn't check for updates right now.")
            return
        release, current = result, self.port.current_version()
        if not release.newer_than(current):
            if manual:
                self.dialogs.info(f"Pixel Cat is up to date (version {current}).")
            return
        if release.asset_for(self.port.arch()) is None:
            log.info("update %s has no build for %s", release.version, self.port.arch())
            if manual:
                self.dialogs.info(f"Pixel Cat {release.version} isn't available for this Mac yet.")
            return
        os_now = self._os_version()
        try:
            too_old = bool(os_now) and Version(release.min_macos) > Version(os_now)
        except FeedError:
            too_old = False
        if too_old:
            if manual:
                self.dialogs.info(f"Pixel Cat {release.version} needs macOS {release.min_macos} or newer "
                                  f"(this Mac has {os_now}).")
            return
        warning = ""
        if failed.is_failed(release.version):
            if not manual:
                log.info("not offering %s again: it was rolled back before", release.version)
                return
            warning = (f"Warning: Pixel Cat {release.version} was installed on this Mac before and didn't work, "
                       "so it was rolled back.")
        if self.dialogs.ask_install(release, current, warning):
            self._download(release)

    # ------------------------------------------------------------------ installing
    def _download(self, release: Release) -> None:
        asset = release.asset_for(self.port.arch())
        key = self._key()
        if asset is None or self._closed:
            return
        ui = _WorkerUI(self._bridge, self.dialogs)
        self.checking = True                     # (nothing else starts meanwhile)
        last = [-1]

        def progress(done: int, total: int) -> None:
            pct = int(done * 100 / total) if total else 0
            if pct != last[0]:
                last[0] = pct
                ui.progress(f"Downloading Pixel Cat {release.version}... {pct}%")

        def work() -> Path:
            ui.progress(f"Downloading Pixel Cat {release.version}...")
            return feed.download_asset(asset, key, get=self._get, progress=progress)
        self._in_thread(work, lambda result: self._downloaded(release, result))

    def _downloaded(self, release: Release, result: Path | BaseException) -> None:
        self.checking = False
        if self._closed:
            if isinstance(result, Path):
                result.unlink(missing_ok=True)
            return
        if isinstance(result, BaseException):
            log.warning("update download failed: %s", result)
            self.dialogs.done()
            self.dialogs.info(str(result) if isinstance(result, UpdateError) else "The download didn't work.")
            return
        self._flush_save()
        savegate.pause()
        self.installing = True
        ui = _WorkerUI(self._bridge, self.dialogs)
        self._in_thread(lambda: self.port.install(release, result, ui),
                        lambda res: self._installed(release, result, res))

    def _installed(self, release: Release, dmg: Path, result: InstallResult | BaseException) -> None:
        self.installing = False
        self.dialogs.done()
        if isinstance(result, BaseException):
            log.error("install crashed", exc_info=result)
            result = InstallResult("failed", "The update didn't work. Pixel Cat stays as it was.")
        log.info("install result: %s %s", result.status, result.message)
        if result.status == "relaunched":
            if not self._closed:
                self._quit_app()                              # saves are paused: nothing is written on the way out
            return
        savegate.resume()
        dmg.unlink(missing_ok=True)
        if result.status == "rolled_back":
            failed.remember(release.version)
        if result.status != "cancelled":
            self.dialogs.info(result.message or ("The update didn't work, so Pixel Cat went back to the version "
                                                 "you had. Your progress is unchanged."))
        if self._quit_wanted and not self._closed:
            self._quit_wanted = False
            self._quit_app()

    def defer_quit(self) -> bool:
        """The user asked to quit: True (and quit once the install is over) while an install is running."""
        if not self.installing:
            return False
        self._quit_wanted = True
        log.info("quit deferred until the update is over")
        return True

    # ------------------------------------------------------------------ uninstalling
    def uninstall(self) -> None:
        """Menu -> Settings -> Uninstall Pixel Cat...: confirm, export the progress, then the port removes everything."""
        if self._closed or not self.active():
            return
        if self.installing or self.checking:
            self.dialogs.info("Pixel Cat is busy updating. Try again in a moment.")
            return
        go, keep = self.dialogs.confirm_uninstall()
        if not go:
            return
        self._flush_save()
        savegate.pause()
        path: Path | None = None
        if keep:
            path = self._choose_export_path()
            try:
                if path is None:
                    raise OSError("no file chosen")
                self._export_to(path)
            except OSError as e:
                log.warning("progress not exported (%s): the uninstall stops", e)
                savegate.resume()
                self.dialogs.info("Pixel Cat wasn't uninstalled: your progress couldn't be saved to a file."
                                  if path is not None else "Pixel Cat wasn't uninstalled.")
                return
        self.installing = True                    # (no quit, no second check while it runs)
        self._in_thread(lambda: self.port.uninstall(path), self._uninstalled)

    def _uninstalled(self, result: Any) -> None:
        self.installing = False
        message = getattr(result, "message", "") or "Pixel Cat couldn't be uninstalled completely."
        if not isinstance(result, BaseException) and not getattr(result, "ok", False) \
                and getattr(result, "nothing_done", False):
            log.error("uninstall failed before it changed anything: %s", result)
            savegate.resume()
            self.dialogs.info(message)
            return
        # Once the port has started removing things nothing may be written again (a save would bring the data folder
        # and the Keychain item back): say what happened and end the process.
        if isinstance(result, BaseException) or not getattr(result, "ok", False):
            log.error("uninstall failed part-way: %s", result)
            self.dialogs.info(message if not isinstance(result, BaseException) else
                              "Pixel Cat couldn't be uninstalled completely. It will close now.")
        else:
            log.info("uninstalled")
        logging.shutdown()
        self._hard_exit(0)
