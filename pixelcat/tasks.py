"""Long-term tasks: standing jobs the user gives the cat - "every weekday at 9:00 look at my mail
and tell me what's important", "every time Joschua writes on Teams, answer him", "when a new
file lands in Downloads, sort it into my folders".

* The AI proposes one with the ``create_task`` tool; the user approves it on a card - and decides
  there whether it may act on its own (admin rights and command lines still always ask) or must
  ask first.  Only the user can give a task that permission (never the AI).
* A task's trigger is a schedule (a clock time on some days, every N minutes, or once at a
  date) or an event - the same events as ``wait_for`` (a notification, a window opening /
  closing / showing a text, a file, a new GitHub release, a web page or feed) - or, when none of
  them fits, a check script the AI wrote (checkscript.py; shown and approved, never changed).
  The watch thread of ``watch.py`` checks it, cheaply and without the model; tasks never time out,
  are kept in the save until the user deletes them, and come back with every start (the cat starts
  with Windows once a task is approved).
* When it fires, the app runs the task in a chat of its own (saved in the chat history; the
  user's open chat is put aside and comes back afterwards), with the model it was set up with,
  in its work mode (background by default), and tells the user what came of it.
"""
from __future__ import annotations

import logging
import re
import threading
import time as _time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from .llm.watch import WEB_KINDS, Watch, WatchError

log = logging.getLogger(__name__)

TRIGGERS = ("schedule", "notification", "window_opened", "window_closed", "window_text", "file", *WEB_KINDS, "script")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MAX_TASKS = 30
MIN_EVERY = 5                       # minutes
MAX_EVERY = 7 * 24 * 60
CATCH_UP = 12 * 3600                # a run missed while the cat was off is done late within this time
RETRY = 300                         # seconds: a trigger that can't be watched right now is tried again
_DAY_WORDS = {"monday": "mon", "tuesday": "tue", "wednesday": "wed", "thursday": "thu", "friday": "fri",
              "saturday": "sat", "sunday": "sun", "mo": "mon", "tu": "tue", "tues": "tue", "we": "wed", "th": "thu",
              "thur": "thu", "thurs": "thu", "fr": "fri", "sa": "sat", "su": "sun"}
_TRIGGER_SYN = {"time": "schedule", "clock": "schedule", "timer": "schedule", "daily": "schedule", "every": "schedule",
                "interval": "schedule", "cron": "schedule", "notifications": "notification", "message": "notification",
                "messages": "notification", "email": "notification", "mail": "notification", "toast": "notification",
                "window_open": "window_opened", "opened": "window_opened", "window_close": "window_closed",
                "closed": "window_closed", "text": "window_text", "download": "file", "folder": "file",
                "new_file": "file", "release": "github_release", "github": "github_release",
                "new_release": "github_release", "releases": "github_release", "page": "web_page",
                "website": "web_page", "web": "web_page", "url": "web_page", "webpage": "web_page", "rss": "feed",
                "atom": "feed", "blog": "feed", "news": "feed"}


class TaskError(Exception):
    """A task can't be set up like that - the message says why (for the AI and the user)."""


@dataclass
class Task:
    id: int
    title: str
    instruction: str                 # what to do each time (the AI's words, approved by the user)
    trigger: str                     # see TRIGGERS
    time: str = ""                   # schedule: "HH:MM"
    days: list[str] = field(default_factory=list)   # schedule: [] = every day
    every: int = 0                   # schedule: every N minutes (instead of a clock time)
    date: str = ""                   # schedule: once, on this day ("YYYY-MM-DD", with time)
    app: str = ""                    # events: the app / window
    text: str = ""                   # events: a text to look for (a sender, a message, a file name)
    path: str = ""                   # file: a file or folder
    gone: bool = False               # window_text / web_page: when the text goes away
    url: str = ""                    # web triggers: the address (github_release: owner/name)
    check_every: int = 0             # web triggers: minutes between checks (0: the default)
    download: str = ""               # github_release: download the new release's file ('auto' = the installer)
    script: str = ""                 # script: the check script the user approved (Python, checkscript.py)
    script_sha: str = ""             # ...its SHA-256 (a changed file never runs)
    admin_script: str = ""           # its admin part (adminpart.py): runs WITH ADMIN RIGHTS when the check fires
    admin_sha: str = ""
    admin_explain: str = ""          # ...what it does, step by step - the AI's words the user approved
    repeat: bool = True              # False: once, then the task is done
    mode: str = "background"         # background | foreground
    auto: bool = False               # the user let it act without asking
    model: str = ""                  # the model it runs with ("" = the default)
    enabled: bool = True
    request: str = ""                # the user's words when it was set up
    created: float = field(default_factory=_time.time)
    last_run: float = 0.0
    runs: int = 0
    last_result: str = ""
    last_chat: str = ""              # the chat of its latest run (chat history id)
    error: str = ""                  # why its trigger can't be watched right now

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Any) -> "Task | None":
        if not isinstance(d, dict):
            return None
        keys = set(cls.__dataclass_fields__)
        try:
            t = cls(**{k: v for k, v in d.items() if k in keys})
        except TypeError:
            return None
        if t.trigger not in TRIGGERS or not isinstance(t.id, int) or not str(t.instruction).strip():
            return None
        t.days = [x for x in t.days if x in DAYS] if isinstance(t.days, list) else []
        t.mode = t.mode if t.mode in ("background", "foreground") else "background"
        t.auto, t.enabled, t.repeat = t.auto is True, t.enabled is not False, t.repeat is not False
        return t

    # -- words for people ------------------------------------------------------------------
    def when(self) -> str:
        return self._when() + (" - then its admin part runs (with admin rights)" if self.admin_sha else "")

    def _when(self) -> str:
        if self.trigger == "schedule":
            if self.every:
                h, m = divmod(self.every, 60)
                span = (f"{h} h {m} min" if h and m else f"{h} hour{'s' if h != 1 else ''}" if h
                        else f"{m} minutes")
                return f"every {span}"
            if self.date:
                return f"once on {self.date} at {self.time}"
            return f"{days_words(self.days)} at {self.time}"
        if self.trigger == "script":
            from .llm import webwatch

            return (("every time " if self.repeat else "once, when ") + "its check script says so (it runs every "
                    f"{webwatch.every('script', self.check_every)} min, {self.script.count(chr(10))} lines of Python)")
        if self.trigger in WEB_KINDS:
            from .llm import webwatch

            what = {"github_release": f"{self.url} has a new release"
                                      + (f" (with '{self.text}' in its name)" if self.text else ""),
                    "web_page": (f"{self.url} {'stops showing' if self.gone else 'shows'} '{self.text}'" if self.text
                                 else f"{self.url} changes"),
                    "feed": f"a new post in {self.url}" + (f" about '{self.text}'" if self.text else "")}[self.trigger]
            out = ("every time " if self.repeat else "once, when ") + what + \
                f" (checked every {webwatch.every(self.trigger, self.check_every)} min)"
            if self.download:
                out += (" - then its installer is downloaded into Downloads" if self.download == "auto" else
                        f" - then its file '{self.download}' is downloaded into Downloads")
            return out
        what = {"notification": f"a new {self.app or 'any app'} notification",
                "window_opened": f"a {self.app or self.text} window opens",
                "window_closed": f"the {self.app} window closes",
                "window_text": f"{self.app} {'stops showing' if self.gone else 'shows'} '{self.text}'",
                "file": f"a new or changed file in {self.path}"}[self.trigger]
        if self.trigger == "notification" and self.text:
            what += f" with '{self.text}'"
        elif self.trigger == "file" and self.text:
            what += f" (name with '{self.text}')"
        return ("every time " if self.repeat else "once, when ") + what

    def status(self) -> str:
        if not self.enabled:
            return "paused"
        if self.error:
            return "can't watch: " + self.error
        return "on"

    # -- the schedule ------------------------------------------------------------------------
    def next_time(self, now: datetime | None = None) -> datetime | None:
        """When a schedule runs next (a missed run is done late, once); None: never again."""
        now = now or datetime.now()
        if self.trigger != "schedule":
            return None
        if self.every:
            base = datetime.fromtimestamp(self.last_run or self.created)
            nxt = base + timedelta(minutes=self.every)
            return max(nxt, now + timedelta(seconds=20))     # (overdue: soon, not in a rush at start-up)
        hh, mm = (int(x) for x in self.time.split(":"))
        if self.date:
            at = datetime.strptime(self.date, "%Y-%m-%d").replace(hour=hh, minute=mm)
            if self.last_run >= at.timestamp():
                return None
            if at < now:
                return now + timedelta(seconds=20) if (now - at).total_seconds() < CATCH_UP else None
            return at
        today = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if self._day_ok(today) and today <= now and self.last_run < today.timestamp() < now.timestamp() \
                and today.timestamp() > self.created and (now - today).total_seconds() < CATCH_UP:
            return now + timedelta(seconds=20)               # (missed today's run: the cat wasn't running)
        for i in range(0, 8):
            day = today + timedelta(days=i)
            if day > now and self._day_ok(day):
                return day
        return None

    def _day_ok(self, d: datetime) -> bool:
        return not self.days or DAYS[d.weekday()] in self.days


def days_words(days: list[str]) -> str:
    s = [d for d in DAYS if d in days]
    if not s or len(s) == 7:
        return "every day"
    if s == list(DAYS[:5]):
        return "every weekday"
    if s == ["sat", "sun"]:
        return "every weekend day"
    return "every " + ", ".join(d.capitalize() for d in s)


# ------------------------------------------------------------------ what the AI asked for -> a Task
def parse_time(raw: str) -> str:
    """'9', '9:00', '09.30', '5pm', '17:05' -> 'HH:MM'."""
    s = str(raw).strip().lower().replace(" ", "").replace(".", ":").replace("h", ":")
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?:?(am|pm)?", s)
    if not m:
        raise TaskError(f"'{raw}' isn't a clock time - use HH:MM, like 09:00 or 17:30")
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if m.group(3) == "pm" and h < 12:
        h += 12
    elif m.group(3) == "am" and h == 12:
        h = 0
    if h > 23 or mi > 59:
        raise TaskError(f"'{raw}' isn't a clock time")
    return f"{h:02d}:{mi:02d}"


def parse_days(raw: Any) -> list[str]:
    """'weekdays', 'mon,wed,fri', ['saturday', 'sunday'], 'daily' -> the days ([] = every day)."""
    words = [str(x) for x in raw] if isinstance(raw, list) else re.split(r"[\s,;/+&]+", str(raw or ""))
    out: set[str] = set()
    for w in (x.strip().lower().rstrip(".") for x in words):
        if not w or w in ("daily", "everyday", "every", "day", "days", "all", "always", "on", "each", "and"):
            continue
        if w in ("weekdays", "weekday", "workdays", "workday", "mon-fri"):
            out |= set(DAYS[:5])
        elif w in ("weekends", "weekend"):
            out |= {"sat", "sun"}
        elif w in DAYS or w in _DAY_WORDS:
            out.add(_DAY_WORDS.get(w, w))
        else:
            raise TaskError(f"'{w}' isn't a day - use e.g. 'weekdays', 'mon,wed,fri' or 'daily'")
    return [d for d in DAYS if d in out] if 0 < len(out) < 7 else []


def make(args: dict[str, Any], tid: int, resolve_path: Callable[[str], str] | None = None) -> Task:
    """A Task from create_task's arguments (checked, normalised) - or TaskError."""
    title = " ".join(str(args.get("title") or "").split())[:60]
    instruction = str(args.get("instruction") or "").strip()[:2000]
    if not title or not instruction:
        raise TaskError("a task needs a short title and the instruction (what to do each time)")
    trig = str(args.get("when") or "").strip().lower()
    trig = _TRIGGER_SYN.get(trig, trig)
    if trig not in TRIGGERS:
        raise TaskError(f"when must be one of: {', '.join(TRIGGERS)}")
    t = Task(tid, title, instruction, trig, mode=str(args.get("mode") or "background").lower(),
             repeat=args.get("repeat") is not False, request=str(args.get("_request") or "")[:1500])
    if t.mode not in ("background", "foreground"):
        raise TaskError("mode must be background or foreground")
    if trig == "schedule":
        every = args.get("every_minutes")
        if every not in (None, "", 0, "0"):
            try:
                t.every = int(float(every))
            except (TypeError, ValueError):
                raise TaskError("every_minutes must be a number") from None
            if not MIN_EVERY <= t.every <= MAX_EVERY:
                raise TaskError(f"every_minutes must be between {MIN_EVERY} and {MAX_EVERY}")
        elif args.get("time"):
            t.time = parse_time(str(args["time"]))
            date = str(args.get("date") or "").strip().lower()
            if date:
                today = datetime.now().date()
                if date in ("today", "heute"):
                    d = today
                elif date in ("tomorrow", "morgen"):
                    d = today + timedelta(days=1)
                else:
                    try:
                        d = datetime.strptime(date, "%Y-%m-%d").date()
                    except ValueError:
                        raise TaskError("date must be YYYY-MM-DD (or today / tomorrow)") from None
                t.date, t.repeat = d.isoformat(), False
                if t.next_time() is None:
                    raise TaskError(f"{t.date} {t.time} is in the past")
            else:
                t.days = parse_days(args.get("days"))
        else:
            raise TaskError("a schedule needs time (HH:MM, with days or a date) or every_minutes")
        t.repeat = not t.date                     # (a clock time or an interval repeats; once = a date)
    elif trig in WEB_KINDS:
        from urllib.parse import urlparse

        from .llm import webwatch

        raw = str(args.get("url") or args.get("repo") or "").strip()
        if not raw:
            raise TaskError("github_release needs url (the repository: owner/name)" if trig == "github_release"
                            else f"{trig} needs url (the address to watch)")
        if trig == "github_release":
            try:
                t.url = webwatch.parse_repo(raw)
            except webwatch.WebError as exc:
                raise TaskError(str(exc)) from None
        else:
            u = urlparse(raw if "://" in raw else "https://" + raw)
            if u.scheme not in ("http", "https") or not u.hostname or "." not in u.hostname:
                raise TaskError("url must be a web address (https://...)")
            t.url = u.geturl()[:500]
        t.text = str(args.get("text") or "").strip()[:200]
        t.gone = args.get("gone") is True
        t.check_every = webwatch.every(trig, args.get("check_every"))
        t.download = download_wish(args.get("download"))
        if t.download and trig != "github_release":
            raise TaskError("download only works with github_release (the new release's file)")
    elif trig == "script":
        from .llm import checkscript, webwatch

        try:
            t.script = checkscript.check_source(str(args.get("script") or ""))
        except checkscript.CheckError as exc:
            raise TaskError(str(exc)) from None
        if not t.script.strip():
            raise TaskError("a script trigger needs script (the check, in Python)")
        t.script_sha = checkscript.sha(t.script)
        t.check_every = webwatch.every("script", args.get("check_every"))
    else:
        t.app = str(args.get("app") or "").strip()[:80]
        t.text = str(args.get("text") or "").strip()[:200]
        t.gone = args.get("gone") is True
        if trig == "notification" and not (t.app or t.text):
            raise TaskError("a notification trigger needs app (e.g. 'Teams') and/or text (e.g. the sender's name)")
        if trig in ("window_opened", "window_closed") and not (t.app or t.text):
            raise TaskError(f"{trig} needs app (the app or a word of the window's title)")
        if trig == "window_text" and not (t.app and t.text):
            raise TaskError("window_text needs app (the window) and text (what it shows)")
        if trig == "file":
            raw = str(args.get("path") or "").strip()
            if not raw:
                raise TaskError("a file trigger needs path (a file or a folder, e.g. 'downloads')")
            t.path = resolve_path(raw) if resolve_path else raw
    admin = str(args.get("admin_script") or "").strip()
    if admin:
        from .llm import adminpart, checkscript

        try:
            t.admin_script = checkscript.check_source(admin)
        except checkscript.CheckError as exc:
            raise TaskError(f"admin_script: {exc}") from None
        t.admin_sha = checkscript.sha(t.admin_script)
        t.admin_explain = "\n".join(" ".join(ln.split()) for ln in str(args.get("admin_explain") or "").strip()
                                    .splitlines() if ln.strip())[:3000]
        if len(t.admin_explain) < adminpart.MIN_EXPLAIN:
            raise TaskError("an admin part needs admin_explain: step by step, what it downloads, runs, changes and "
                            "deletes - the user reads it before saying yes")
    elif args.get("admin_explain"):
        raise TaskError("admin_explain without admin_script - leave it out (or add the admin part)")
    return t


def download_wish(raw: Any) -> str:
    """The AI's 'download' wish: '' (none), 'auto' (the release's installer) or a file name pattern."""
    s = str(raw if raw is not None else "").strip().strip("'\"")
    if s.lower() in ("", "false", "no", "0", "none", "off"):
        return ""
    if s.lower() in ("true", "yes", "1", "auto", "installer", "the installer", "windows installer", "setup"):
        return "auto"
    return s[:80]


def watch_for(t: Task, wid: int, phase: str = "") -> Watch:
    """The watch that fires this task (``phase='reset'``: the hidden step before a repeat, see
    TaskManager.arm)."""
    if t.trigger == "schedule":
        at = t.next_time()
        if at is None:
            raise WatchError("its time has passed")
        return Watch(wid, "time", f"task: {t.title}", then=t.instruction, request=t.request, at=at.timestamp(),
                     until=0.0, task=t.id)
    kind, gone = t.trigger, t.gone
    if phase == "reset":
        if t.trigger == "web_page":
            gone = not t.gone
        else:
            kind, gone = ("window_text", not t.gone) if t.trigger == "window_text" else ("window_opened", False)
    path = t.path
    if t.trigger == "script":
        from .llm import checkscript

        path = str(checkscript.folder(t.id) / "check.py")
    return Watch(wid, kind, f"task: {t.title}", then=t.instruction, request=t.request, app=t.app, text=t.text,
                 gone=gone, path=path, until=0.0, task=t.id, phase=phase, url=t.url, every=t.check_every,
                 download=t.download if phase != "reset" else "", sha=t.script_sha)


class TaskManager:
    """The user's long-term tasks and their watches."""

    def __init__(self, watches: Any, items: list[dict[str, Any]], changed: Callable[[], None]) -> None:
        self.watches = watches
        self.changed = changed                       # (called on the GUI thread - or soon after, by the app)
        self.tasks: list[Task] = [t for t in (Task.from_dict(d) for d in items or []) if t is not None]
        self._lock = threading.Lock()
        self._timers: dict[int, threading.Timer] = {}

    def get(self, tid: int) -> Task | None:
        return next((t for t in self.tasks if t.id == tid), None)

    def new_id(self) -> int:
        return max([t.id for t in self.tasks] + [0]) + 1

    def to_list(self) -> list[dict[str, Any]]:
        return [t.to_dict() for t in self.tasks]

    def start(self) -> None:
        """After the watches are restored: every switched-on task without its watch gets one.  Check scripts are
        written again from the save (a file changed meanwhile would be refused - this puts the approved one back)."""
        from .llm import checkscript

        for t in self.tasks:
            if t.trigger == "script" and t.script:
                try:
                    checkscript.write(t.id, t.script)
                except OSError:
                    log.exception("task #%d: its check script can't be written", t.id)
        armed = {w.task for w in self.watches.all() if w.task}
        for w in self.watches.all():
            t = self.get(w.task) if w.task else None
            if w.task and (t is None or not t.enabled):
                self.watches.cancel_task(w.task)
        for t in self.tasks:
            if t.enabled and t.id not in armed:
                self.arm(t)

    def add(self, t: Task) -> None:
        if len(self.tasks) >= MAX_TASKS:
            raise TaskError(f"There are {MAX_TASKS} long-term tasks already - delete one first.")
        self.tasks.append(t)
        self.arm(t)

    def remove(self, tid: int) -> Task | None:
        t = self.get(tid)
        if t is None:
            return None
        self.tasks.remove(t)
        self.disarm(tid)
        if t.trigger == "script":
            from .llm import checkscript

            checkscript.remove(tid)                      # (its script, state and files)
        return t

    def set_enabled(self, tid: int, on: bool) -> Task | None:
        t = self.get(tid)
        if t is None:
            return None
        t.enabled, t.error = on, ""
        self.disarm(tid)
        if on:
            self.arm(t)
        return t

    def disarm(self, tid: int) -> None:
        timer = self._timers.pop(tid, None)
        if timer is not None:
            timer.cancel()
        self.watches.cancel_task(tid)

    def arm(self, t: Task, phase: str = "", seed: dict[str, Any] | None = None) -> None:
        """Watch for the task's trigger (on a thread: reading windows or the web can take a moment).  A trigger
        that can't be watched now (no such window yet, notifications unreadable, offline) is tried again
        every few minutes; the task shows why meanwhile.  ``seed``: a web watch that just fired - what it saw
        (the release, the page) is where the next one starts: no extra request, nothing missed in between."""
        self.disarm(t.id)

        def work() -> None:
            if self.get(t.id) is not t or not t.enabled:
                return
            ph = phase
            try:
                if t.trigger == "script":
                    from .llm import checkscript

                    checkscript.write(t.id, t.script)
                w = watch_for(t, self.watches.new_id(), ph)
                if seed is not None and w.kind in (*WEB_KINDS, "script"):
                    w.state.update({k: v for k, v in seed.items() if not k.startswith("_")
                                    and k not in ("files", "note", "error", "told")})
                if w.kind == "script":
                    self.watches.checker.baseline(w)        # (its file is the approved one; it just ran)
                elif seed is not None and w.kind in WEB_KINDS:
                    pass                                    # (what it saw is where it goes on - no request)
                elif w.kind == "window_closed":
                    try:
                        self.watches.checker.baseline(w)
                    except WatchError:                  # (no such window now: first wait until one opens)
                        ph = "reset"
                        w = watch_for(t, self.watches.new_id(), ph)
                        self.watches.checker.baseline(w)
                else:
                    already = self.watches.checker.baseline(w) if w.kind != "time" else ""
                    if already and t.trigger in ("window_text", "web_page") and ph != "reset":
                        ph = "reset"                    # (shown already: fire when it shows up again)
                        w = watch_for(t, self.watches.new_id(), ph)
                        self.watches.checker.baseline(w)
                w.phase = ph
                if self.get(t.id) is not t or not t.enabled:
                    return
                self.watches.add(w)
                if t.error:
                    t.error = ""
                    self.changed()
            except WatchError as exc:
                if t.trigger == "schedule":
                    t.enabled, t.error = False, ""      # (a date that has passed: done)
                else:
                    t.error = str(exc)[:200]
                    timer = threading.Timer(RETRY, lambda: self.arm(t, phase, seed))
                    timer.daemon = True
                    self._timers[t.id] = timer
                    timer.start()
                log.info("task #%d can't be watched now: %s", t.id, exc)
                self.changed()
            except Exception:  # noqa: BLE001 - one task must not break the others
                log.exception("task #%d: arming failed", t.id)

        threading.Thread(target=work, name="pixelcat-task-arm", daemon=True).start()

    def describe(self) -> str:
        """For the list_tasks tool and /tasks."""
        if not self.tasks:
            return "There are no long-term tasks."
        lines = []
        for t in self.tasks:
            last = (f"last run {datetime.fromtimestamp(t.last_run):%d %b %H:%M}" + (f": {t.last_result[:120]}"
                    if t.last_result else "")) if t.last_run else "not run yet"
            nxt = t.next_time() if t.trigger == "schedule" and t.enabled else None
            lines.append(f"#{t.id} {t.title} - {t.when()} - {t.status()}"
                         + (f", next {nxt:%a %H:%M}" if nxt else "")
                         + (", acts on its own" if t.auto else ", asks first") + f" ({t.mode}) - {last}")
        return "\n".join(lines)
