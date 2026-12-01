"""One switch that stops everything the app saves (save.dat, the chats, keys.dat) while an update copies and
swaps the data, so what is copied is what stays (and a rolled-back app finds it unchanged).  Not the same as a
locked save: this is temporary and resumes after a rollback; an uninstall never resumes it."""
from __future__ import annotations

import threading

from .domain.secrets import SecretStoreUnavailable

_lock = threading.Lock()
_paused = 0


def pause() -> None:
    global _paused
    with _lock:
        _paused += 1


def resume() -> None:
    global _paused
    with _lock:
        _paused = max(0, _paused - 1)


def paused() -> bool:
    return _paused > 0


def check(what: str = "saving") -> None:
    """Raises SecretStoreUnavailable while paused (callers already keep their data and try again later)."""
    if _paused > 0:
        raise SecretStoreUnavailable(f"{what} is paused while Pixel Cat updates itself - try again in a minute")
