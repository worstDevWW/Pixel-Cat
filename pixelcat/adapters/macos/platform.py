"""The macOS adapter put together: :func:`build` makes the :class:`~pixelcat.ports.Platform`."""
from __future__ import annotations

from .apps import MacApps
from .autostart import MacAutostart
from .ax import MacAccessibility
from .capture import MacCapture
from .clipboard import MacClipboard
from .display import MacDisplay
from .inputs import MacInput
from .keychain import MacSecretStore
from .notifications import MacNotifications
from .processes import MacProcesses
from .profile import MAC
from .selfupdate import MacSelfUpdate, uninstall_app
from .storage import MacInstaller, MacKnownFolders, MacSaveMarks
from . import system as system_module
from .system import MacSystem
from .windows import MacWindows
from ...ports import Platform


def build() -> Platform:
    system, secrets, autostart = MacSystem(), MacSecretStore(), MacAutostart()
    updates = MacSelfUpdate(secrets, release_lock=system_module.release_single_instance,
                            acquire_lock=system.acquire_single_instance, autostart_off=lambda: autostart.set(False))
    return Platform(
        name="macos", display=MacDisplay(), windows=MacWindows(), input=MacInput(), clipboard=MacClipboard(),
        accessibility=MacAccessibility(), capture=MacCapture(), system=system, apps=MacApps(),
        processes=MacProcesses(), notifications=MacNotifications(), secrets=secrets,
        folders=MacKnownFolders(), autostart=autostart, save_marks=MacSaveMarks(),
        installer=MacInstaller(lambda delete: uninstall_app(updates, None, delete), system.acquire_single_instance), profile=MAC, updates=updates,
    )
