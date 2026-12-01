"""Where the self-update keeps its files, all under the data folder (a dev build's is ``PixelCat Dev``)."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Layout:
    data: Path                                   # the app's data folder

    @property
    def signing(self) -> Path:
        return self.data / "signing"             # the local signing keychain and its password (0700)

    @property
    def updates(self) -> Path:
        return self.data / "updates"

    @property
    def backup(self) -> Path:
        return self.updates / "backup"

    @property
    def backup_data(self) -> Path:
        return self.backup / "data"              # save.dat, save.bak, keys.dat, config.json, chats/

    @property
    def staging(self) -> Path:
        return self.updates / "staging.noindex"  # (.noindex: Spotlight skips it, LaunchServices never sees it)

    @property
    def failed(self) -> Path:
        return self.updates / "failed"

    @property
    def pending(self) -> Path:
        return self.updates / "pending.json"

    @property
    def health(self) -> Path:
        return self.updates / "health.json"

    @property
    def resign_failed(self) -> Path:
        return self.updates / "resign-failed.json"

    # backups and failed bundles have no ".app" extension: LaunchServices must not register them (System Settings
    # resolves a bundle id through it and could store a grant for the wrong copy)
    def backup_app(self, install: Path) -> Path:
        return self.backup / f"{install.name}.bak"

    def previous_backup_app(self, install: Path) -> Path:
        return self.backup / f"{install.name}.prev"

    def failed_app(self, install: Path, version: str) -> Path:
        return self.failed / f"{install.stem}-{version}.failed"


@dataclass(frozen=True)
class Context:
    """What this copy of the app is."""

    layout: Layout
    bundle: Path | None            # the .app it runs from (None: a source run)
    bundle_id: str
    version: str
    dev: bool                      # the dev channel (its own data folder, Keychain service and signing name)
