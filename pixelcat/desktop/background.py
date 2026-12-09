"""Background mode: the chat's hands without the user's mouse and keyboard.

* Messages: clicks, drags, hovering, keys and text posted straight to one window (classic Windows
  apps take them while they're behind other windows; browsers and newer apps ignore them).
* The cat's own pen (inputs.pen_path) for apps that only take real pointer input (WinUI/UWP like
  Windows 11's Paint): ``floated`` puts the window on top for a moment without making it the active
  window - the user's mouse pointer and keyboard are never used.  ``takes_mouse_messages`` tells
  which way an app needs.
* ``guard``: an app that comes to the front by itself while it's worked on goes back where
  it was, and the window the user was in gets the keyboard back.
* Minimized windows stay minimized: messages to a control's own handle (``click_control``)
  work then too.  ``park`` restores one behind everything (a picture is needed: drawing, dragging).
* ``start_minimized``: apps the cat opens in background mode end up minimized without taking the
  front (front locked while starting, every new window minimized the moment it shows up).
* ``is_web_app``: browsers and browser-based apps (Teams, ...) - they ignore posted input and a
  posted click can pull them to the front, so they only get UI Automation.
* ``launch``: starting an app without it taking the front (best effort - some apps insist).

Nothing here moves the pointer or presses real keys.  The higher level (UI Automation, the
cat's own browser) lives in uia.py and catbrowser.py; llm/agent.py picks the way per action.
"""
from __future__ import annotations

import atexit
import ctypes
import logging
import os
import subprocess
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes
from typing import Any, Callable, Iterator

from . import inputs, win32

log = logging.getLogger(__name__)
u32 = win32.user32

WM_NULL, WM_KEYDOWN, WM_KEYUP, WM_CHAR = 0x0, 0x100, 0x101, 0x102
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x104, 0x105
WM_MOUSEMOVE, WM_MOUSEWHEEL, WM_MOUSEHWHEEL = 0x200, 0x20A, 0x20E
_BUTTON_MSG = {"left": (0x201, 0x202, 0x203, 0x1), "right": (0x204, 0x205, 0x206, 0x2),
               "middle": (0x207, 0x208, 0x209, 0x10), "back": (0x20B, 0x20C, 0x20D, 0x20),
               "forward": (0x20B, 0x20C, 0x20D, 0x40)}
_XBUTTON = {"back": 1 << 16, "forward": 2 << 16}     # (which X button: the high word of wParam)
MK_SHIFT, MK_CONTROL = 0x4, 0x8
EM_REPLACESEL = 0xC2
SMTO_ABORTIFHUNG = 0x2
CWP_SKIPINVISIBLE, CWP_SKIPTRANSPARENT = 0x1, 0x4
GCL_STYLE, CS_DBLCLKS = -26, 0x8
GW_HWNDNEXT, GW_HWNDPREV, GW_CHILD = 2, 3, 5
SW_SHOWNOACTIVATE, SW_SHOWMINNOACTIVE = 4, 7
HWND_BOTTOM = wintypes.HWND(1)
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE, SWP_NOOWNERZORDER = 0x1, 0x2, 0x10, 0x200
STARTF_USESHOWWINDOW = 0x1
TEXT_CLASSES = ("edit", "richedit", "richedit20w", "richedit50w", "richeditd2dpt", "tmemo", "scintilla")


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), ("hwndActive", wintypes.HWND),
                ("hwndFocus", wintypes.HWND), ("hwndCapture", wintypes.HWND), ("hwndMenuOwner", wintypes.HWND),
                ("hwndMoveSize", wintypes.HWND), ("hwndCaret", wintypes.HWND), ("rcCaret", wintypes.RECT)]


u32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(GUITHREADINFO)]
u32.GetGUIThreadInfo.restype = wintypes.BOOL
u32.ChildWindowFromPointEx.argtypes = [wintypes.HWND, wintypes.POINT, wintypes.UINT]
u32.ChildWindowFromPointEx.restype = wintypes.HWND
u32.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
u32.EnumChildWindows.argtypes = [wintypes.HWND, win32.WNDENUMPROC, wintypes.LPARAM]
u32.EnumChildWindows.restype = wintypes.BOOL
u32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
u32.GetClientRect.restype = wintypes.BOOL
u32.ScreenToClient.restype = wintypes.BOOL
u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
u32.PostMessageW.restype = wintypes.BOOL
u32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM, wintypes.UINT,
                                    wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
u32.SendMessageTimeoutW.restype = ctypes.c_size_t
u32.GetClassLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
u32.GetClassLongPtrW.restype = ctypes.c_size_t
u32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
u32.GetWindow.restype = wintypes.HWND
u32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                             wintypes.UINT]
u32.SetWindowPos.restype = wintypes.BOOL
u32.GetKeyboardState.argtypes = [ctypes.POINTER(ctypes.c_ubyte)]
u32.GetKeyboardState.restype = wintypes.BOOL
u32.SetKeyboardState.argtypes = [ctypes.POINTER(ctypes.c_ubyte)]
u32.SetKeyboardState.restype = wintypes.BOOL
u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
u32.GetWindowThreadProcessId.restype = wintypes.DWORD
u32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
u32.PeekMessageW.restype = wintypes.BOOL


class Refused(Exception):
    """This can't be done in the background (the message says why).  ``foreground``: the real
    mouse/keyboard could do it (the app may ask the user to switch) - else never (passwords)."""

    def __init__(self, message: str, foreground: bool = False) -> None:
        super().__init__(message)
        self.foreground = foreground


# ------------------------------------------------------------------ helpers
def _lparam(x: int, y: int) -> int:
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


def _post(h: int, msg: int, wp: int, lp: int) -> bool:
    return bool(u32.PostMessageW(h, msg, wp, lp))


def _sync(h: int, ms: int = 1500) -> bool:
    """One round trip to the window's thread (False: it's hung).  NOTE: a sent message is handled
    at the thread's next GetMessage - before anything posted - so this alone doesn't mean what
    was posted is done (that's ``_drain``)."""
    res = ctypes.c_size_t()
    return bool(u32.SendMessageTimeoutW(h, WM_NULL, 0, 0, SMTO_ABORTIFHUNG, ms, ctypes.byref(res)))


def _drain(h: int, n: int) -> bool:
    """Wait until the window's thread has handled (up to) ``n`` messages posted before: each round
    trip lets at most one posted message through (the thread handles one between two GetMessage)."""
    for _ in range(max(1, n) + 1):
        if not _sync(h):
            return False
    return True


def thread_of(hwnd: int) -> int:
    return int(u32.GetWindowThreadProcessId(hwnd, None))


def focus_of(hwnd: int) -> int:
    """The window that has the keyboard focus inside ``hwnd``'s app (even when it's in the back)."""
    info = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
    if u32.GetGUIThreadInfo(thread_of(hwnd), ctypes.byref(info)) and info.hwndFocus:
        return int(info.hwndFocus)
    return hwnd


def _child_by_rect(h: int, x: int, y: int) -> int:
    """The topmost visible child of ``h`` whose rectangle holds screen point (x, y) (0: none).  For
    when ChildWindowFromPointEx gives up - e.g. inside a window that is see-through/click-through for
    a moment (opened_invisibly)."""
    c = int(u32.GetWindow(h, GW_CHILD) or 0)
    for _ in range(500):
        if not c:
            return 0
        if u32.IsWindowVisible(c) and not win32.get_exstyle(c) & WS_EX_TRANSPARENT:
            r = win32.RECT()
            u32.GetWindowRect(c, ctypes.byref(r))
            if r.left <= x < r.right and r.top <= y < r.bottom:
                return c
        c = int(u32.GetWindow(c, GW_HWNDNEXT) or 0)
    return 0


def child_at(top: int, x: int, y: int) -> tuple[int, int, int]:
    """The innermost window at screen point (x, y) inside ``top`` and the point in its client
    coordinates (that's where a classic app expects a click)."""
    h = top
    for _ in range(32):
        pt = wintypes.POINT(x, y)
        u32.ScreenToClient(h, ctypes.byref(pt))
        child = int(u32.ChildWindowFromPointEx(h, pt, CWP_SKIPINVISIBLE | CWP_SKIPTRANSPARENT) or 0)
        if not child or child == h:
            child = _child_by_rect(h, x, y)
        if not child or child == h:
            break
        h = child
    pt = wintypes.POINT(x, y)
    u32.ScreenToClient(h, ctypes.byref(pt))
    return h, pt.x, pt.y


def is_text_box(hwnd: int) -> bool:
    return win32.class_name(hwnd).lower() in TEXT_CLASSES


def client_point(h: int, x: int, y: int) -> tuple[int, int] | None:
    """Screen point (x, y) in control ``h``'s client pixels - None if it isn't on the control.
    (Also for minimized windows: UI Automation reports their controls where Windows keeps them.)"""
    pt = wintypes.POINT(x, y)
    u32.ScreenToClient(h, ctypes.byref(pt))
    rc = wintypes.RECT()
    u32.GetClientRect(h, ctypes.byref(rc))
    return (pt.x, pt.y) if 0 <= pt.x < rc.right and 0 <= pt.y < rc.bottom else None


_WEB_TOPS = ("chrome_widgetwin_", "teamswebview", "mozillawindowclass")
_WEB_CHILDREN = {"chrome_renderwidgethosthwnd", "chrome_widgetwin_0", "chrome_widgetwin_1", "mozillawindowclass"}


def is_web_app(top: int) -> bool:
    """A browser or a browser-based app (Teams, new Outlook, Slack, Discord, WhatsApp, VS Code ...
    - Chromium, WebView2, Electron): it ignores posted mouse and keyboard input while it isn't
    active, and a posted click can make it jump to the front.  Only UI Automation works there."""
    cls = win32.class_name(top).lower()
    if cls.startswith(_WEB_TOPS):
        return True
    found: list[bool] = []

    def _cb(h, _lp):  # type: ignore[no-untyped-def]
        if win32.class_name(h).lower() in _WEB_CHILDREN:
            found.append(True)
            return False
        return True

    u32.EnumChildWindows(top, win32.WNDENUMPROC(_cb), 0)
    return bool(found)


# ------------------------------------------------------------------ the user keeps the front
@contextmanager
def guard(target: int, own_pid: int = 0) -> Iterator[None]:
    """While inside: if ``target``'s app takes the front (some activate themselves on a click),
    the window the user was in gets it back and ``target`` goes back to its place."""
    fg = int(u32.GetForegroundWindow() or 0)
    above = int(u32.GetWindow(target, GW_HWNDPREV) or 0) if target else 0
    try:
        yield
    finally:
        if fg and target and fg != target and not inputs.same_app(fg, target):
            time.sleep(0.15)
            now = int(u32.GetForegroundWindow() or 0)
            if now and now != fg and inputs.same_app(now, target) and u32.IsWindow(fg):
                try:
                    inputs.bring_to_front(fg, timeout=0.8)
                except RuntimeError:
                    pass
                if above and u32.IsWindow(above):
                    u32.SetWindowPos(target, above, 0, 0, 0, 0,
                                     SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_NOOWNERZORDER)
                log.info("background: %s took the front - gave it back", win32.window_text(now)[:40])


# ------------------------------------------------------------------ minimized windows
def park(hwnd: int) -> bool:
    """Restore a minimized window without activating it, behind the other windows (window_action
    restore in background mode).  True if it was minimized."""
    if not u32.IsIconic(hwnd):
        return False
    u32.ShowWindowAsync(hwnd, SW_SHOWNOACTIVATE)
    end = time.time() + 1.5
    while u32.IsIconic(hwnd) and time.time() < end:
        time.sleep(0.05)
    u32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_NOOWNERZORDER)
    time.sleep(0.25)                               # (it draws itself again)
    return True


# ------------------------------------------------------------------ see-through windows
# A window made see-through (layered, alpha 0-1 of 255) is still drawn for PrintWindow and - at
# alpha 1, not 0 - still hit by the cat's pen, but the user sees nothing of it.  With WS_EX_TRANSPARENT
# too, the user's clicks pass through it.
WS_EX_LAYERED, WS_EX_TRANSPARENT = 0x80000, 0x20
LWA_COLORKEY, LWA_ALPHA = 0x1, 0x2
u32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.COLORREF, ctypes.c_ubyte, wintypes.DWORD]
u32.SetLayeredWindowAttributes.restype = wintypes.BOOL
u32.GetLayeredWindowAttributes.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.COLORREF),
                                           ctypes.POINTER(ctypes.c_ubyte), ctypes.POINTER(wintypes.DWORD)]
u32.GetLayeredWindowAttributes.restype = wintypes.BOOL
u32.RedrawWindow.argtypes = [wintypes.HWND, ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
u32.RedrawWindow.restype = wintypes.BOOL
u32.SetWindowRgn.argtypes = [wintypes.HWND, ctypes.c_void_p, wintypes.BOOL]
u32.SetWindowRgn.restype = ctypes.c_int
u32.GetWindowRgn.argtypes = [wintypes.HWND, ctypes.c_void_p]
u32.GetWindowRgn.restype = ctypes.c_int
gdi32 = ctypes.windll.gdi32
gdi32.CreateRectRgn.argtypes = [ctypes.c_int] * 4
gdi32.CreateRectRgn.restype = ctypes.c_void_p
gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
gdi32.DeleteObject.restype = wintypes.BOOL
RDW_REPAINT = 0x1 | 0x4 | 0x80 | 0x400           # invalidate, erase, all children, frame


def _opacity(hwnd: int) -> int | None:
    """How opaque the window is (255: not see-through) - None: it draws its own transparency (a colour
    key or per-pixel alpha), which can't be changed and put back safely."""
    if not win32.get_exstyle(hwnd) & WS_EX_LAYERED:
        return 255
    key, alpha, flags = wintypes.COLORREF(), ctypes.c_ubyte(), wintypes.DWORD()
    if not u32.GetLayeredWindowAttributes(hwnd, ctypes.byref(key), ctypes.byref(alpha), ctypes.byref(flags)):
        return None
    if flags.value & LWA_COLORKEY:
        return None
    return alpha.value if flags.value & LWA_ALPHA else 255


def _see_through(hwnd: int, alpha: int, click_through: bool) -> None:
    ex = win32.get_exstyle(hwnd) | WS_EX_LAYERED
    win32.set_exstyle(hwnd, ex | WS_EX_TRANSPARENT if click_through else ex & ~WS_EX_TRANSPARENT)
    u32.SetLayeredWindowAttributes(hwnd, 0, alpha, LWA_ALPHA)


def _put_back_look(hwnd: int, ex: int, alpha: int) -> None:
    """The window's own extended style and opacity again (as before ``_see_through``)."""
    if not u32.IsWindow(hwnd):
        return
    win32.set_exstyle(hwnd, ex)
    if ex & WS_EX_LAYERED:
        u32.SetLayeredWindowAttributes(hwnd, 0, alpha, LWA_ALPHA)
    else:
        u32.RedrawWindow(hwnd, None, None, RDW_REPAINT)


_opened: dict[int, list[int]] = {}               # window -> [depth, ex style, opacity, see-through, user's window]


def _give_front_back(target: int, prev: int) -> bool:
    """If ``target``'s app has the front now, the window the user was in (``prev``) gets it back - at
    once (no waiting)."""
    now = int(u32.GetForegroundWindow() or 0)
    if not prev or now == prev or not now or not inputs.same_app(now, target) or not u32.IsWindow(prev) \
            or inputs.same_app(prev, target):
        return False
    try:
        inputs.bring_to_front(prev, timeout=0.5, eager=True)
    except RuntimeError:
        pass
    log.info("background: %s took the front - gave it back", win32.window_text(now)[:40])
    return True


class _FrontKeeper:
    """While the cat works in ``target`` unseen - and ``after`` seconds more (an app its pen touched
    may activate itself a bit later) - the user keeps the front: if ``target``'s app takes it, the
    window the user was in last gets it back within milliseconds.  The user switching windows meanwhile
    is fine (that's then the window they get back)."""

    def __init__(self, target: int, prev: int) -> None:
        self.target, self.prev = target, prev
        self.until = float("inf")
        threading.Thread(target=self._watch, name="keep-front", daemon=True).start()

    def release(self, after: float = 1.2) -> None:
        self.until = time.monotonic() + after

    def _watch(self) -> None:
        while time.monotonic() < self.until and u32.IsWindow(self.target):
            now = int(u32.GetForegroundWindow() or 0)
            if now and not inputs.same_app(now, self.target):
                self.prev = now                    # (where the user is - that's who gets the front back)
            elif now:
                _give_front_back(self.target, self.prev)
            time.sleep(0.005)


def keep_front(target: int, prev: int, seconds: float = 1.2) -> None:
    """For a moment after the cat's pen worked in ``target``: see _FrontKeeper."""
    if prev and not inputs.same_app(prev, target):
        _FrontKeeper(target, prev).release(seconds)


@contextmanager
def opened_invisibly(hwnd: int) -> Iterator[bool]:
    """A minimized window opened for a moment - see-through, click-through and not activatable, behind
    every other window: its picture can be taken and the cat's pen can work in it while the user sees
    nothing - then minimized again and given its own look back (also when something fails).  Yields True
    if it is open invisibly (also inside an outer call), False if it wasn't minimized (nothing changed).
    An app that activates itself meanwhile (apps the cat's pen touched may, the moment they're restored)
    gives the front straight back (_FrontKeeper): the user can't see it, so it's never their doing."""
    st = _opened.get(hwnd)
    if st is not None:
        st[0] += 1
        try:
            yield True
        finally:
            st[0] -= 1
        return
    if not u32.IsIconic(hwnd):
        yield False
        return
    ex, alpha = win32.get_exstyle(hwnd), _opacity(hwnd)
    prev = int(u32.GetForegroundWindow() or 0)
    st = [1, ex, 255 if alpha is None else alpha, int(alpha is not None), prev]
    _opened[hwnd] = st
    keeper = _FrontKeeper(hwnd, prev) if prev and not inputs.same_app(prev, hwnd) else None
    try:
        win32.set_exstyle(hwnd, ex | WS_EX_NOACTIVATE)
        if alpha is not None:
            _see_through(hwnd, 0, True)
        u32.ShowWindowAsync(hwnd, SW_SHOWNOACTIVATE)
        end = time.time() + 2.0
        while u32.IsIconic(hwnd) and time.time() < end:
            time.sleep(0.02)
        u32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_NOOWNERZORDER)
        time.sleep(0.3)                            # (it draws itself again)
        yield True
    finally:
        _opened.pop(hwnd, None)
        _close_again(hwnd, ex, st[2], alpha is not None, keeper.prev if keeper else prev)
        if keeper is not None:
            keeper.release()


def _close_again(hwnd: int, ex: int, alpha: int, hidden: bool, prev: int) -> None:
    if not u32.IsWindow(hwnd):
        return
    _give_front_back(hwnd, prev)
    if not u32.IsIconic(hwnd):
        u32.ShowWindowAsync(hwnd, SW_SHOWMINNOACTIVE)
        end = time.time() + 1.5
        while not u32.IsIconic(hwnd) and time.time() < end:
            time.sleep(0.05)
        time.sleep(0.15)                           # (the minimize animation - unseen - is over)
    if hidden:
        _put_back_look(hwnd, ex, alpha)
    else:
        win32.set_exstyle(hwnd, ex)


def _close_all() -> None:
    """At exit: no window stays opened invisibly."""
    for h, st in list(_opened.items()):
        _opened.pop(h, None)
        _close_again(h, st[1], st[2], bool(st[3]), 0)


atexit.register(_close_all)


# ------------------------------------------------------------------ mouse by message
def _mods(keys: list[int] | None) -> int:
    return (MK_CONTROL if 0x11 in (keys or []) else 0) | (MK_SHIFT if 0x10 in (keys or []) else 0)


def click(top: int, x: int, y: int, button: str = "left", count: int = 1, keys: list[int] | None = None) -> int:
    """A click at screen point (x, y) of window ``top`` - posted to the control there.  Returns
    the window that got it."""
    if button not in _BUTTON_MSG:
        raise Refused(f"the mouse's {button} button only works in the foreground", foreground=True)
    h, cx, cy = child_at(top, x, y)
    return click_control(h, cx, cy, button, count, keys)


def click_control(h: int, cx: int | None = None, cy: int | None = None, button: str = "left", count: int = 1,
                  keys: list[int] | None = None) -> int:
    """A click posted straight to control ``h`` at its client point (default: its middle) - also
    while its window is minimized."""
    if button not in _BUTTON_MSG:
        raise Refused(f"the mouse's {button} button only works in the foreground", foreground=True)
    if cx is None or cy is None:
        rc = wintypes.RECT()
        u32.GetClientRect(h, ctypes.byref(rc))
        cx, cy = rc.right // 2, rc.bottom // 2
    down, up, dbl, flag = _BUTTON_MSG[button]
    xb = _XBUTTON.get(button, 0)
    mk = _mods(keys)
    lp = _lparam(cx, cy)
    dblclks = bool(u32.GetClassLongPtrW(h, GCL_STYLE) & CS_DBLCLKS)
    _post(h, WM_MOUSEMOVE, mk, lp)
    for n in range(max(1, count)):
        _post(h, dbl if n % 2 == 1 and dblclks else down, xb | mk | flag, lp)
        _post(h, up, xb | mk, lp)
    _drain(h, 2 + 2 * max(1, count))
    return h


def _local(h: int, x: int, y: int) -> tuple[int, int]:
    pt = wintypes.POINT(int(x), int(y))
    u32.ScreenToClient(h, ctypes.byref(pt))
    return pt.x, pt.y


def drag(top: int, points: list[tuple[int, int]], button: str = "left", keys: list[int] | None = None,
         seconds: float = 0.6, cancel: threading.Event | None = None) -> int:
    """Press at the first screen point, move through the others, let go at the last one - all
    posted to the control under the first point (it "has the mouse captured", as with a real
    drag), in its client coordinates.  The button is always let go."""
    if button not in _BUTTON_MSG or button in _XBUTTON:
        raise Refused(f"dragging with the mouse's {button} button only works in the foreground", foreground=True)
    h, cx, cy = child_at(top, *points[0])
    down, up, _dbl, flag = _BUTTON_MSG[button]
    mk = _mods(keys)
    last = (cx, cy)
    with _held(h, [k for k in keys or [] if k in (0x10, 0x11, 0x12)]):
        _post(h, WM_MOUSEMOVE, mk, _lparam(cx, cy))
        _post(h, down, mk | flag, _lparam(cx, cy))
        try:
            _drain(h, 2)
            time.sleep(0.05)
            start, n = time.perf_counter(), 0
            for x, y, at in inputs._route(points, seconds):
                if cancel is not None and cancel.is_set():
                    break
                wait = start + at - time.perf_counter()
                if wait > 0:
                    time.sleep(wait)
                last = _local(h, x, y)
                _post(h, WM_MOUSEMOVE, mk | flag, _lparam(*last))
                n += 1
                if n % 4 == 0:
                    _drain(h, 4)                    # (the app keeps up, like with a hand on the mouse)
        finally:
            _post(h, up, mk, _lparam(*last))
            _drain(h, 6)
    return h


def hover(top: int, x: int, y: int) -> int:
    """The mouse 'over' screen point (x, y) of ``top`` - a posted move to the control there."""
    h, cx, cy = child_at(top, x, y)
    _post(h, WM_MOUSEMOVE, 0, _lparam(cx, cy))
    _drain(h, 2)
    return h


def press_hold(top: int, x: int, y: int, seconds: float, button: str = "left", keys: list[int] | None = None,
               cancel: threading.Event | None = None) -> int:
    """A long press at screen point (x, y), posted: down, ``seconds``, up (always let go)."""
    if button not in _BUTTON_MSG or button in _XBUTTON:
        raise Refused(f"a long press with the mouse's {button} button only works in the foreground", foreground=True)
    h, cx, cy = child_at(top, x, y)
    down, up, _dbl, flag = _BUTTON_MSG[button]
    mk = _mods(keys)
    with _held(h, [k for k in keys or [] if k in (0x10, 0x11, 0x12)]):
        _post(h, WM_MOUSEMOVE, mk, _lparam(cx, cy))
        _post(h, down, mk | flag, _lparam(cx, cy))
        try:
            _drain(h, 2)
            inputs._wait(seconds, cancel)
        finally:
            _post(h, up, mk, _lparam(cx, cy))
            _drain(h, 2)
    return h


# window classes that only take real pointer input (WinUI 3, UWP, XAML islands, browsers)
_POINTER_ONLY = {"microsoft.ui.content.desktopchildsitebridge", "windows.ui.core.corewindow",
                 "applicationframewindow", "applicationframeinputsinkwindow", "inputsitewindowclass",
                 "windows.ui.composition.desktopwindowcontentbridge"} | _WEB_CHILDREN


def takes_mouse_messages(top: int, x: int, y: int) -> bool:
    """Whether the control at screen point (x, y) of ``top`` handles posted mouse messages: classic
    Windows controls do; WinUI / UWP / XAML / browser content only takes real pointer input (the
    cat's pen, there)."""
    if is_web_app(top) or win32.class_name(top).lower() in _POINTER_ONLY:
        return False
    h, _cx, _cy = child_at(top, x, y)
    for _ in range(32):
        if not h or h == top:
            break
        if win32.class_name(h).lower() in _POINTER_ONLY:
            return False
        h = int(u32.GetParent(h) or 0)
    return True


# ------------------------------------------------------------------ on top for the cat's pen
GWL_EXSTYLE, WS_EX_NOACTIVATE, WS_EX_TOPMOST = -20, 0x08000000, 0x8
HWND_TOPMOST, HWND_NOTOPMOST = wintypes.HWND(-1), wintypes.HWND(-2)
u32.GetParent.argtypes = [wintypes.HWND]
u32.GetParent.restype = wintypes.HWND


def _below_of(hwnd: int) -> int:
    """The nearest visible, not-always-on-top window above ``hwnd`` (to put it back under)."""
    h = int(u32.GetWindow(hwnd, GW_HWNDPREV) or 0)
    for _ in range(500):
        if not h:
            return 0
        if u32.IsWindowVisible(h) and not win32.get_exstyle(h) & WS_EX_TOPMOST:
            return h
        h = int(u32.GetWindow(h, GW_HWNDPREV) or 0)
    return 0


def _region_of(hwnd: int) -> int | None:
    """A copy of the window's own region (most windows have none: None)."""
    h = gdi32.CreateRectRgn(0, 0, 0, 0)
    if u32.GetWindowRgn(hwnd, h) in (2, 3):         # SIMPLEREGION, COMPLEXREGION
        return h
    gdi32.DeleteObject(h)
    return None


@contextmanager
def floated(hwnd: int, box: tuple[int, int, int, int] | None = None) -> Iterator[bool]:
    """``hwnd`` on top of the other windows for a moment WITHOUT becoming the active window (it
    can't be activated meanwhile - the user's window keeps the keyboard): what the cat's pen
    touches is on top.  It's see-through meanwhile (alpha 1 of 255: the pen still hits it, the user
    sees nothing) and with ``box`` (screen pixels) only that part of it is there at all - the user's
    clicks anywhere else still reach their windows.  Afterwards it goes back to its place and look.
    Yields whether it was invisible (an app that draws its own transparency shows on top instead)."""
    ex = win32.get_exstyle(hwnd)
    alpha = _opacity(hwnd)
    hide = alpha is not None
    was_top = bool(ex & WS_EX_TOPMOST)
    above = _below_of(hwnd)
    fg = int(u32.GetForegroundWindow() or 0)
    flags = SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_NOOWNERZORDER
    old_rgn: int | None = None
    rgn_set = False
    keeper = _FrontKeeper(hwnd, fg) if fg and not inputs.same_app(fg, hwnd) else None
    try:
        win32.set_exstyle(hwnd, ex | WS_EX_NOACTIVATE)
        if hide:
            _see_through(hwnd, 1, False)
        if box is not None:
            old_rgn = _region_of(hwnd)
            wr = win32.RECT()
            u32.GetWindowRect(hwnd, ctypes.byref(wr))
            rgn = gdi32.CreateRectRgn(box[0] - wr.left, box[1] - wr.top, box[2] - wr.left, box[3] - wr.top)
            rgn_set = bool(u32.SetWindowRgn(hwnd, rgn, False))      # (the window owns it now)
            if not rgn_set:
                gdi32.DeleteObject(rgn)
        if not was_top:
            u32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags)
        time.sleep(0.08 if hide else 0.25)          # (a shown one is drawn on top before the pen comes)
        yield hide
    finally:
        if not was_top:
            u32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, flags)
            u32.SetWindowPos(hwnd, wintypes.HWND(above) if above and u32.IsWindow(above) else HWND_BOTTOM,
                             0, 0, 0, 0, flags)
        if rgn_set and u32.IsWindow(hwnd):
            u32.SetWindowRgn(hwnd, old_rgn, False)
        elif old_rgn:
            gdi32.DeleteObject(old_rgn)
        if hide:
            _put_back_look(hwnd, ex, 255 if alpha is None else alpha)
        elif u32.IsWindow(hwnd):
            win32.set_exstyle(hwnd, ex)
        if keeper is not None:
            keeper.release()


@contextmanager
def unclipped(hwnd: int) -> Iterator[None]:
    """Inside ``floated`` with a box: the whole window for a moment (its own picture is cut to the
    box otherwise) - click-through meanwhile, so the user's clicks still reach their windows."""
    rgn = _region_of(hwnd)
    ex = win32.get_exstyle(hwnd)
    win32.set_exstyle(hwnd, ex | WS_EX_TRANSPARENT)
    u32.SetWindowRgn(hwnd, None, False)
    try:
        yield
    finally:
        if u32.IsWindow(hwnd):
            if rgn and not u32.SetWindowRgn(hwnd, rgn, False):
                gdi32.DeleteObject(rgn)
            win32.set_exstyle(hwnd, ex)
        elif rgn:
            gdi32.DeleteObject(rgn)


def wheel(top: int, x: int, y: int, clicks: int, horizontal: bool = False, keys: list[int] | None = None) -> int:
    h, _cx, _cy = child_at(top, x, y)
    mk = (MK_CONTROL if 0x11 in (keys or []) else 0) | (MK_SHIFT if 0x10 in (keys or []) else 0)
    step = 1 if clicks > 0 else -1
    with _held(h, [k for k in keys or [] if k in (0x10, 0x11, 0x12)]):
        for _ in range(abs(clicks)):
            delta = (step * 120) & 0xFFFF
            _post(h, WM_MOUSEHWHEEL if horizontal else WM_MOUSEWHEEL, (delta << 16) | mk, _lparam(x, y))
            time.sleep(0.02)
        _drain(h, abs(clicks) + 1)
    return h


# ------------------------------------------------------------------ classic text boxes
WM_GETTEXT, WM_GETTEXTLENGTH, EM_SETSEL = 0xD, 0xE, 0xB1
GWL_STYLE, ES_PASSWORD, ES_READONLY = -16, 0x20, 0x800


def _send(h: int, msg: int, wp: int, lp: int, ms: int = 2000) -> int | None:
    res = ctypes.c_size_t()
    if not u32.SendMessageTimeoutW(h, msg, wp, lp, SMTO_ABORTIFHUNG, ms, ctypes.byref(res)):
        return None
    return int(res.value)


def is_password(hwnd: int) -> bool:
    return is_text_box(hwnd) and bool(win32.get_style(hwnd) & ES_PASSWORD)


def read_text(hwnd: int) -> str | None:
    """The whole text of a classic text box (None: it doesn't answer)."""
    n = _send(hwnd, WM_GETTEXTLENGTH, 0, 0)
    if n is None:
        return None
    buf = ctypes.create_unicode_buffer(n + 2)
    if _send(hwnd, WM_GETTEXT, n + 1, ctypes.addressof(buf)) is None:
        return None
    return buf.value


def replace_range(hwnd: int, start: int, end: int, text: str) -> bool:
    """Replace characters start..end of a classic text box (undoable, like typing)."""
    if is_password(hwnd) or win32.get_style(hwnd) & ES_READONLY:
        return False
    if _send(hwnd, EM_SETSEL, start, end) is None:
        return False
    buf = ctypes.create_unicode_buffer(text)
    return _send(hwnd, EM_REPLACESEL, 1, ctypes.addressof(buf), 3000) is not None


def append_text(hwnd: int, text: str) -> bool:
    """Add text at the end of a classic text box."""
    n = _send(hwnd, WM_GETTEXTLENGTH, 0, 0)
    return n is not None and replace_range(hwnd, n, n, text.replace("\r\n", "\n").replace("\n", "\r\n"))


# ------------------------------------------------------------------ keyboard by message
def _key_lparam(vk: int, up: bool) -> int:
    scan = u32.MapVirtualKeyW(vk, 0) & 0xFF
    lp = 1 | (scan << 16)
    if vk in inputs._EXTENDED:
        lp |= 1 << 24
    if up:
        lp |= (1 << 30) | (1 << 31)
    return lp


@contextmanager
def _held(target: int, mods: list[int]) -> Iterator[None]:
    """Make the app's thread believe ``mods`` (ctrl, shift, alt) are held: its input state is shared
    for a moment with a helper thread of ours that sets them.  Always put back.  (A fresh helper
    thread each time: a long-lived thread's input queue can be left in a state where SetKeyboardState
    no longer sticks - e.g. after it borrowed another app's queue to give the user the front back.)"""
    if not mods:
        yield
        return
    tid = thread_of(target)
    ready, done = threading.Event(), threading.Event()

    def helper() -> None:
        msg = wintypes.MSG()
        u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)          # (a message queue of its own first)
        me = threading.get_native_id()
        attached = bool(u32.AttachThreadInput(me, tid, True)) if tid and tid != me else False
        state = (ctypes.c_ubyte * 256)()
        before = (ctypes.c_ubyte * 256)()
        u32.GetKeyboardState(before)
        ctypes.memmove(state, before, 256)
        for k in mods:
            state[k] |= 0x80
            state[{0x11: 0xA2, 0x10: 0xA0, 0x12: 0xA4}.get(k, k)] |= 0x80      # (the left key too)
        try:
            u32.SetKeyboardState(state)
            ready.set()
            done.wait(60)
        finally:
            u32.SetKeyboardState(before)
            if attached:
                u32.AttachThreadInput(me, tid, False)
            ready.set()

    th = threading.Thread(target=helper, name="held-keys", daemon=True)
    th.start()
    ready.wait(2.0)
    try:
        yield
    finally:
        _drain(target, 3 * len(mods) + 8)            # (the keys posted meanwhile are handled with them held)
        done.set()
        th.join(3.0)


def keys(top: int, combos: list[tuple[str, list[int]]], hold: float = 0.0,
         cancel: threading.Event | None = None) -> int:
    """Key presses posted to the control with the keyboard focus in ``top``'s app.  Returns how
    many were sent."""
    target = focus_of(top)
    done = 0
    for _name, vks in combos:
        if cancel is not None and cancel.is_set():
            break
        mods = [k for k in vks if k in inputs.MODIFIERS]
        main = [k for k in vks if k not in inputs.MODIFIERS] or mods[-1:]
        if 0x5B in mods:
            raise Refused("Windows-key shortcuts only work in the foreground", foreground=True)
        alt = 0x12 in mods
        down, up = (WM_SYSKEYDOWN, WM_SYSKEYUP) if alt else (WM_KEYDOWN, WM_KEYUP)
        with _held(target, mods):
            for k in mods:
                _post(target, down, k, _key_lparam(k, False))
            for k in main:
                _post(target, down, k, _key_lparam(k, False))
            if hold > 0:
                inputs._wait(hold, cancel)
            for k in reversed(main):
                _post(target, up, k, _key_lparam(k, True))
            for k in reversed(mods):
                _post(target, up, k, _key_lparam(k, True))
            if not mods:
                _drain(target, 3 * len(main) + 2)
        done += 1
        time.sleep(0.05)
    return done


def type_text(top: int, text: str, cancel: threading.Event | None = None) -> str:
    """Text into the control with the keyboard focus: inserted in one go into classic text
    boxes ("inserted"), else character by character ("typed")."""
    target = focus_of(top)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if is_password(target):
        raise Refused("the keyboard focus is on a password field - I never type passwords")
    if is_text_box(target):
        buf = ctypes.create_unicode_buffer(text.replace("\n", "\r\n"))
        res = ctypes.c_size_t()
        if u32.SendMessageTimeoutW(target, EM_REPLACESEL, 1, ctypes.addressof(buf), SMTO_ABORTIFHUNG, 3000,
                                   ctypes.byref(res)):
            return "inserted"
    data = text.replace("\n", "\r").encode("utf-16-le")
    for i in range(0, len(data), 2):
        if cancel is not None and cancel.is_set():
            break
        _post(target, WM_CHAR, data[i] | (data[i + 1] << 8), 1)
        if i % 64 == 62:
            _drain(target, 32)
    _drain(target, 32)
    return "typed"


# ------------------------------------------------------------------ starting apps
LSFW_LOCK, LSFW_UNLOCK = 1, 2
u32.LockSetForegroundWindow.argtypes = [wintypes.UINT]
u32.LockSetForegroundWindow.restype = wintypes.BOOL


def launch(target: list[str] | str, cwd: str | None = None, minimized: bool = False) -> None:
    """Start an app asking it not to take the front (most classic apps listen) - or to start
    minimized.  (Packaged apps like Windows 11's Notepad ignore it: ``start_minimized``.)"""
    show = SW_SHOWMINNOACTIVE if minimized else SW_SHOWNOACTIVATE
    if isinstance(target, list):
        si = subprocess.STARTUPINFO()
        si.dwFlags |= STARTF_USESHOWWINDOW
        si.wShowWindow = show
        subprocess.Popen(target, shell=False, close_fds=True, startupinfo=si, cwd=cwd)
    else:
        os.startfile(target, "open", arguments="", cwd=cwd, show_cmd=show)  # type: ignore[call-arg]


def app_windows(own_pid: int) -> dict[int, bool]:
    """The app windows on the taskbar now (not the cat's own): window -> minimized."""
    out: dict[int, bool] = {}

    def _cb(h, _lp):  # type: ignore[no-untyped-def]
        if u32.IsWindowVisible(h) and not win32.is_cloaked(h) and win32.window_pid(h) != own_pid:
            ex = win32.get_exstyle(h)
            app = bool(ex & win32.WS_EX_APPWINDOW)
            if (app or not ex & win32.WS_EX_TOOLWINDOW) and (app or not u32.GetWindow(h, win32.GW_OWNER)):
                out[int(h)] = bool(u32.IsIconic(h))
        return True

    u32.EnumWindows(win32.WNDENUMPROC(_cb), 0)
    return out


def start_minimized(start: Callable[[], None], own_pid: int, settle: float = 8.0,
                    cancel: threading.Event | None = None) -> tuple[list[int], bool]:
    """Start an app (``start``) so that it ends up minimized without taking the front: the front
    is locked meanwhile (that works while the cat's own app has it - right after the user typed
    in its chat), and every new app window is minimized the moment it shows up - also a window
    that was minimized and got restored for this start.  If the app takes the front anyway, the
    user's window gets it back at once.  Returns (the new windows, whether it took the front)."""
    before = app_windows(own_pid)
    prev = int(u32.GetForegroundWindow() or 0)
    locked = bool(u32.LockSetForegroundWindow(LSFW_LOCK))
    new: list[int] = []
    took = False
    t0, seen = time.monotonic(), 0.0
    try:
        start()
        while time.monotonic() - t0 < settle and not (cancel is not None and cancel.is_set()):
            for h, mini in app_windows(own_pid).items():
                if not mini and (h not in before or before[h]):
                    u32.ShowWindowAsync(h, SW_SHOWMINNOACTIVE)
                if h not in before and h not in new:
                    new.append(h)                      # (also one that started minimized by itself)
                if h not in before or (not mini and before[h]):
                    seen = seen or time.monotonic()
            fg = int(u32.GetForegroundWindow() or 0)
            if fg and fg != prev and win32.window_pid(fg) != own_pid:
                if fg not in before or any(inputs.same_app(fg, h) for h in new):
                    if locked:
                        u32.LockSetForegroundWindow(LSFW_UNLOCK)
                        locked = False
                    if prev and u32.IsWindow(prev):
                        try:
                            inputs.bring_to_front(prev, timeout=0.5)
                        except RuntimeError:
                            pass
                    took = True
                else:
                    prev = fg                          # (the user switched windows meanwhile - fine)
            if seen and time.monotonic() - seen > 1.5:   # (a splash screen may be followed by the main window)
                break
            time.sleep(0.03)
    finally:
        if locked:
            u32.LockSetForegroundWindow(LSFW_UNLOCK)
    if took:
        log.info("background: a starting app took the front - gave it back")
    return [h for h in new if u32.IsWindow(h)], took


def give_back(prev: int, new: list[int]) -> bool:
    """After starting an app: if one of its ``new`` windows took the front, the user's window
    gets it back (the new one stays open behind it)."""
    now = int(u32.GetForegroundWindow() or 0)
    if not prev or not u32.IsWindow(prev) or now == prev or not any(inputs.same_app(now, h) for h in new):
        return False
    try:
        inputs.bring_to_front(prev, timeout=0.8)
    except RuntimeError:
        return False
    return True


def run_quietly(fn: Callable[[], Any]) -> Any:
    """``fn`` with the user's window kept in front."""
    fg = int(u32.GetForegroundWindow() or 0)
    try:
        return fn()
    finally:
        now = int(u32.GetForegroundWindow() or 0)
        if fg and now != fg and u32.IsWindow(fg):
            try:
                inputs.bring_to_front(fg, timeout=0.8)
            except RuntimeError:
                pass
