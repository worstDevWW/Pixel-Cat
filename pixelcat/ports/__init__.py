"""The ports: what the cat needs from the platform it runs on, as plain interfaces.

The core gets a :class:`Platform` (built by ``pixelcat.bootstrap``) and only talks to these ports, never to
an adapter.  Ports use only the standard library and ``pixelcat.domain`` (Qt types only for type checking).
"""
from __future__ import annotations

from dataclasses import dataclass

from ..domain import WINDOWS, Profile
from .desktop import (AccessibilityPort, AppsPort, CapturePort, ClipboardBackup, ClipboardPort, DisplayPort,
                      EscapeWatcher, InputPort, Keys, NotificationFeed, NotificationPort, ProcessPort, Rect,
                      SystemPort, WindowPort)
from .llm import (BrowserSignIn, ChatEvents, ChatJob, ChatRequest, CliSignIn, Conversation, DeviceSignIn,
                  ModelProvider, ProviderInfo)
from .storage import AutostartPort, InstallerPort, KnownFolders, SaveMarks, SecretStore
from .updates import NO_UPDATES, NoUpdates, SelfUpdatePort


@dataclass(frozen=True)
class Platform:
    """Every port, implemented for one platform."""

    name: str                           # "windows", "null" ...
    display: DisplayPort
    windows: WindowPort
    input: InputPort
    clipboard: ClipboardPort
    accessibility: AccessibilityPort
    capture: CapturePort
    system: SystemPort
    apps: AppsPort
    processes: ProcessPort
    notifications: NotificationPort
    secrets: SecretStore
    folders: KnownFolders
    autostart: AutostartPort
    save_marks: SaveMarks
    installer: InstallerPort
    profile: Profile = WINDOWS          # the platform's words and shortcuts (it has a default)
    updates: SelfUpdatePort = NO_UPDATES    # self-update and uninstall of a bundled app (default: none)


__all__ = [
    "AccessibilityPort", "AppsPort", "AutostartPort", "BrowserSignIn", "CapturePort", "ChatEvents", "ChatJob",
    "ChatRequest", "CliSignIn", "ClipboardBackup", "ClipboardPort", "Conversation", "DeviceSignIn", "DisplayPort",
    "EscapeWatcher", "InputPort", "InstallerPort", "Keys", "KnownFolders", "ModelProvider", "NO_UPDATES", "NoUpdates",
    "NotificationFeed", "NotificationPort", "Platform", "ProcessPort", "ProviderInfo", "Rect",
    "SaveMarks", "SecretStore", "SelfUpdatePort", "SystemPort", "WindowPort",
]
