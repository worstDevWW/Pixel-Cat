"""What plays on this PC: Windows' media sessions - the "now playing" of the volume flyout.

Every app that tells Windows what it plays shows up: Spotify, browsers (YouTube, SoundCloud, ...),
Media Player, VLC, Teams calls with music... (``app_name`` makes their ids readable).

``MediaWatcher`` asks Windows once a second - only while someone looks (``set_active``) - on a worker
thread with its own asyncio loop, and hands a list of ``Track``s (Windows' current one first) to
``on_change`` (on that thread: the UI posts it to its own).  ``command`` presses a button of the app that
plays (play/pause, next, previous, seek, shuffle, repeat) - only ever for the user's own clicks in the chat;
the AI has no tool for it.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

log = logging.getLogger(__name__)

POLL_S = 1.0
MAX_ART = 4 * 2 ** 20
STATUS = {0: "closed", 1: "opened", 2: "changing", 3: "stopped", 4: "playing", 5: "paused"}
REPEAT = {0: "none", 1: "track", 2: "list"}
ACTIONS = ("toggle", "play", "pause", "next", "previous", "seek", "shuffle", "repeat")
# app ids (AppUserModelIDs) -> names people know; first match wins
_APPS = (("spotify", "Spotify"), ("msedge", "Edge"), ("microsoftedge", "Edge"), ("chrome", "Chrome"),
         ("firefox", "Firefox"), ("308046b0af4a39cb", "Firefox"), ("brave", "Brave"), ("opera", "Opera"),
         ("vivaldi", "Vivaldi"), ("zunemusic", "Media Player"), ("zunevideo", "Movies & TV"), ("vlc", "VLC"),
         ("applemusic", "Apple Music"), ("itunes", "iTunes"), ("amazonmusic", "Amazon Music"), ("deezer", "Deezer"),
         ("tidal", "TIDAL"), ("youtube", "YouTube Music"), ("soundcloud", "SoundCloud"), ("musicbee", "MusicBee"),
         ("foobar2000", "foobar2000"), ("aimp", "AIMP"), ("winamp", "Winamp"), ("potplayer", "PotPlayer"),
         ("mpv", "mpv"), ("discord", "Discord"), ("teams", "Teams"))


def app_name(source: str) -> str:
    """A media session's app id as people know it ("SpotifyAB.SpotifyMusic_...!Spotify" -> "Spotify")."""
    low = (source or "").lower()
    for key, name in _APPS:
        if key in low:
            return name
    tail = (source or "").split("!")[-1].replace("/", "\\").rsplit("\\", 1)[-1]
    if tail.lower().endswith(".exe"):
        tail = tail[:-4]
    return tail[:24] or "an app"


def fmt_time(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


@dataclass
class Track:
    source: str                       # the app's id (AppUserModelID)
    app: str                          # its name for people
    title: str = ""
    artist: str = ""
    album: str = ""
    status: str = "stopped"           # playing | paused | stopped | changing | opened | closed
    position: float = 0.0             # seconds into the track, at ``at``
    duration: float = 0.0             # seconds (0: unknown - a stream)
    at: float = 0.0                   # time.monotonic() when ``position`` was right
    rate: float = 1.0
    can: frozenset[str] = field(default_factory=frozenset)   # play pause next previous seek shuffle repeat
    shuffle: bool | None = None       # None: the app doesn't say
    repeat: str | None = None         # none | track | list (None: the app doesn't say)
    art: bytes | None = None          # the cover (PNG/JPEG)
    current: bool = False             # the one Windows itself shows

    @property
    def playing(self) -> bool:
        return self.status == "playing"

    @property
    def key(self) -> tuple[str, str, str, str]:
        return self.source, self.title, self.artist, self.album

    def pos_now(self, now: float | None = None) -> float:
        """Where it is now: the last known position, moved on while it plays."""
        p = self.position
        if self.playing:
            p += max(0.0, (time.monotonic() if now is None else now) - self.at) * (self.rate or 1.0)
        return max(0.0, min(p, self.duration) if self.duration else p)


class MediaWatcher:
    """Windows' media sessions, read once a second while ``set_active(True)`` - see the module's text."""

    def __init__(self, on_change: Callable[[list[Track]], None], backend: Any = None) -> None:
        self.on_change = on_change
        self._backend = backend              # tests: a stand-in (async read() / do()); else Windows' own
        self._live: Any = None
        self._lock = threading.Lock()
        self._want = False
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._kick: asyncio.Event | None = None
        self.tracks: list[Track] = []
        self.error = ""

    @property
    def active(self) -> bool:
        return self._want

    def set_active(self, on: bool) -> None:
        with self._lock:
            self._want = bool(on)
            if on and self._thread is None:
                self._thread = threading.Thread(target=self._run, name="media", daemon=True)
                self._thread.start()
            elif on:
                self._poke()

    def command(self, source: str, action: str, value: Any = None) -> bool:
        """Press a button of the app that plays ``source`` (``action`` in ACTIONS).  False: nothing's watched."""
        loop = self._loop
        if action not in ACTIONS or loop is None or not loop.is_running():
            return False
        asyncio.run_coroutine_threadsafe(self._do(source, action, value), loop)
        return True

    # ------------------------------------------------------------------ the worker thread
    def _poke(self) -> None:
        loop, kick = self._loop, self._kick
        if loop is not None and kick is not None and loop.is_running():
            loop.call_soon_threadsafe(kick.set)

    def _run(self) -> None:
        if self._backend is None:
            try:
                import winrt.runtime as rt

                rt.init_apartment(rt.MTA)
            except Exception:  # noqa: BLE001 - already set up on this thread, or no WinRT at all (said below)
                pass
        while True:
            try:
                asyncio.run(self._main())
            except Exception:  # noqa: BLE001 - never takes the app down
                log.exception("media: watcher failed")
                time.sleep(POLL_S)
            with self._lock:
                if not self._want:
                    self._thread = None
                    return

    async def _main(self) -> None:
        self._loop, self._kick = asyncio.get_running_loop(), asyncio.Event()
        try:
            while self._want:
                try:
                    if self._live is None:
                        self._live = self._backend if self._backend is not None else await _WinRT.open()
                    tracks = await self._live.read()
                    self.error = ""
                except Exception as exc:  # noqa: BLE001 - Windows' media service gone, no WinRT: retried
                    log.debug("media: reading failed", exc_info=True)
                    self.error = str(exc) or type(exc).__name__
                    self._live = None if self._backend is None else self._live
                    tracks = []
                self.tracks = tracks
                try:
                    self.on_change(tracks)
                except Exception:  # noqa: BLE001
                    log.exception("media: on_change failed")
                try:
                    await asyncio.wait_for(self._kick.wait(), POLL_S)
                except asyncio.TimeoutError:
                    pass
                self._kick.clear()
        finally:
            self._loop = self._kick = None

    async def _do(self, source: str, action: str, value: Any) -> None:
        try:
            if self._live is not None:
                ok = await self._live.do(source, action, value)
                log.info("media: %s %s -> %s", action, app_name(source), ok)
        except Exception:  # noqa: BLE001
            log.warning("media: %s failed", action, exc_info=True)
        await asyncio.sleep(0.15)                     # (the app needs a moment to tell Windows)
        if self._kick is not None:
            self._kick.set()


class _WinRT:
    """Windows' GlobalSystemMediaTransportControlsSessionManager (pywinrt)."""

    def __init__(self, mgr: Any) -> None:
        self.mgr = mgr
        self._art: dict[str, tuple[tuple[str, str, str], bytes | None, bool]] = {}   # source -> (song, cover, had one)

    @classmethod
    async def open(cls) -> "_WinRT":
        from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as Manager

        return cls(await Manager.request_async())

    def _session(self, source: str) -> Any:
        for s in self.mgr.get_sessions():
            if s.source_app_user_model_id == source:
                return s
        return self.mgr.get_current_session()

    async def read(self) -> list[Track]:
        cur = self.mgr.get_current_session()
        cur_id = cur.source_app_user_model_id if cur is not None else ""
        out = []
        for s in self.mgr.get_sessions():
            try:
                out.append(await self._track(s, cur_id))
            except Exception:  # noqa: BLE001 - one app that answers oddly doesn't hide the others
                log.debug("media: a session didn't answer", exc_info=True)
        out.sort(key=lambda t: not t.current)
        return out

    async def _track(self, s: Any, cur_id: str) -> Track:
        sid = s.source_app_user_model_id or ""
        props = await s.try_get_media_properties_async()
        pb = s.get_playback_info()
        tl = s.get_timeline_properties()
        c = pb.controls
        can = frozenset(name for name, on in (
            ("play", c.is_play_enabled), ("pause", c.is_pause_enabled), ("next", c.is_next_enabled),
            ("previous", c.is_previous_enabled), ("seek", c.is_playback_position_enabled),
            ("shuffle", c.is_shuffle_enabled), ("repeat", c.is_repeat_enabled)) if on)
        start = tl.start_time.total_seconds()
        duration = max(0.0, tl.end_time.total_seconds() - start)
        at = time.monotonic()
        upd = tl.last_updated_time
        if upd is not None and upd.year > 1700:
            age = (datetime.now(timezone.utc) - upd).total_seconds()
            if 0 <= age < 86400:
                at -= age                             # (the position is from then - it moved on since)
        song = (props.title or "", props.artist or "", props.album_title or "")
        old = self._art.get(sid)
        thumb = props.thumbnail
        if old is not None and old[0] == song and (old[1] is not None or old[2] or thumb is None):
            art = old[1]
        else:
            art = None
            if thumb is not None:
                try:
                    art = await _read_stream(thumb)
                except Exception:  # noqa: BLE001 - a song without its cover
                    log.debug("media: no cover", exc_info=True)
            self._art[sid] = (song, art, thumb is not None)
        repeat = pb.auto_repeat_mode
        return Track(sid, app_name(sid), song[0], song[1], song[2], STATUS.get(int(pb.playback_status), "stopped"),
                     max(0.0, tl.position.total_seconds() - start), duration, at, float(pb.playback_rate or 1.0), can,
                     pb.is_shuffle_active, REPEAT.get(int(repeat)) if repeat is not None else None, art,
                     bool(sid) and sid == cur_id)

    async def do(self, source: str, action: str, value: Any) -> bool:
        s = self._session(source)
        if s is None:
            return False
        if action == "toggle":
            return bool(await s.try_toggle_play_pause_async())
        if action == "play":
            return bool(await s.try_play_async())
        if action == "pause":
            return bool(await s.try_pause_async())
        if action == "next":
            return bool(await s.try_skip_next_async())
        if action == "previous":
            return bool(await s.try_skip_previous_async())
        if action == "seek":
            start = s.get_timeline_properties().start_time.total_seconds()
            return bool(await s.try_change_playback_position_async(int(round((start + float(value)) * 10_000_000))))
        if action == "shuffle":
            return bool(await s.try_change_shuffle_active_async(bool(value)))
        if action == "repeat":
            from winrt.windows.media import MediaPlaybackAutoRepeatMode as Mode

            want = {v: k for k, v in REPEAT.items()}.get(str(value), 0)
            return bool(await s.try_change_auto_repeat_mode_async(Mode(want)))
        return False


async def _read_stream(ref: Any) -> bytes | None:
    from winrt.windows.storage.streams import Buffer, InputStreamOptions

    st = await ref.open_read_async()
    try:
        size = int(st.size)
        if not 0 < size <= MAX_ART:
            return None
        buf = await st.read_async(Buffer(size), size, InputStreamOptions.READ_AHEAD)
        return bytes(memoryview(buf))
    finally:
        st.close()
