"""Secrets kept by the platform (no platform calls here)."""
from __future__ import annotations


class Unreadable(Exception):
    """Changed, damaged, or made for another user account."""


class KeyMissing(Unreadable):
    """The store has no key at all (e.g. the Keychain item was deleted) while protected data exists.

    The data isn't necessarily damaged and must never be overwritten with a new key: the app treats the save as
    locked and lets the user start fresh or restore the update backup.  (Windows never raises it.)
    """


class SecretStoreUnavailable(OSError):
    """The platform's secret store can't be used right now (locked, or access denied for this run).

    Unlike :class:`Unreadable` the data itself is fine: callers keep it untouched and don't overwrite it.
    """
