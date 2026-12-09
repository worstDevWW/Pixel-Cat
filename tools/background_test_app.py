"""A classic Win32 test window for background_test.py (developer tool) - plain Windows controls,
like older apps: "PixelCat Classic Test" with a multi-line text box, a button, a check box and a
slider.  Opens without taking the front ("pushy" as 6th argument: "PixelCat Pushy Test", which
restores itself and grabs the front right after starting, like some apps do).  Commands on stdin:
report, focus_edit, quit.  Prints one JSON line per "report" (text, button clicks, checked, slider,
where the mouse last moved over the window itself - client pixels -, foreground) and {"ready": ...} first.
"""
from __future__ import annotations

import ctypes
import json
import queue
import sys
import threading
from ctypes import wintypes

u32 = ctypes.windll.user32
k32 = ctypes.windll.kernel32
comctl = ctypes.windll.comctl32
WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH), ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR)]


u32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                                wintypes.HINSTANCE, ctypes.c_void_p]
u32.CreateWindowExW.restype = wintypes.HWND
u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
u32.DefWindowProcW.restype = ctypes.c_ssize_t
u32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
u32.SendMessageW.restype = ctypes.c_ssize_t
u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
u32.SetFocus.argtypes = [wintypes.HWND]
u32.GetForegroundWindow.restype = wintypes.HWND

WS_OVERLAPPEDWINDOW, WS_CHILD, WS_VISIBLE, WS_BORDER, WS_VSCROLL, WS_TABSTOP = 0xCF0000, 0x40000000, 0x10000000, \
    0x800000, 0x200000, 0x10000
ES_MULTILINE, ES_AUTOVSCROLL, ES_WANTRETURN = 0x4, 0x40, 0x1000
BS_AUTOCHECKBOX = 0x3
WM_COMMAND, WM_DESTROY, WM_CLOSE, WM_APP, WM_MOUSEMOVE = 0x111, 0x2, 0x10, 0x8000, 0x200
BM_GETCHECK, TBM_GETPOS, TBM_SETRANGE = 0xF0, 0x400, 0x406
state = {"clicks": 0}
ids = {}


def text_of(h: int) -> str:
    n = u32.GetWindowTextLengthW(h)
    buf = ctypes.create_unicode_buffer(n + 1)
    u32.GetWindowTextW(h, buf, n + 1)
    return buf.value


def report() -> None:
    fg = u32.GetForegroundWindow()
    print(json.dumps({"text": text_of(ids["edit"]), "clicks": state["clicks"],
                      "checked": bool(u32.SendMessageW(ids["check"], BM_GETCHECK, 0, 0)),
                      "slider": int(u32.SendMessageW(ids["slider"], TBM_GETPOS, 0, 0)),
                      "mouse": state.get("mouse"), "foreground": bool(fg) and fg == ids["main"]}), flush=True)


@WNDPROC
def wndproc(h, msg, wp, lp):  # type: ignore[no-untyped-def]
    if msg == WM_COMMAND and lp == ids.get("button") and (wp >> 16) == 0:
        state["clicks"] += 1
    elif msg == WM_MOUSEMOVE:
        state["mouse"] = [lp & 0xFFFF, (lp >> 16) & 0xFFFF]
    elif msg == WM_APP:
        while not cmds.empty():
            c = cmds.get()
            if c == "report":
                report()
            elif c == "focus_edit":
                u32.SetFocus(ids["edit"])
            elif c == "quit":
                u32.DestroyWindow(h)
        return 0
    elif msg == WM_DESTROY:
        u32.PostQuitMessage(0)
        return 0
    return u32.DefWindowProcW(h, msg, wp, lp)


cmds: queue.Queue[str] = queue.Queue()


def main() -> None:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
    hinst = k32.GetModuleHandleW(None)
    wc = WNDCLASSW(0, wndproc, 0, 0, hinst, None, u32.LoadCursorW(None, 32512), ctypes.c_void_p(16), None,
                   "PixelCatClassicTest")
    u32.RegisterClassW(ctypes.byref(wc))
    x, y, w, h = [int(v) for v in sys.argv[1:5]] if len(sys.argv) >= 5 else [260, 200, 640, 420]
    pushy = "pushy" in sys.argv[5:]                 # behaves like apps that put themselves in front when they start
    main_h = u32.CreateWindowExW(0, "PixelCatClassicTest", "PixelCat Pushy Test" if pushy else "PixelCat Classic Test",
                                 WS_OVERLAPPEDWINDOW, x, y, w, h, None, None, hinst, None)
    ids["main"] = main_h
    ids["edit"] = u32.CreateWindowExW(0x200, "EDIT", "", WS_CHILD | WS_VISIBLE | WS_VSCROLL | ES_MULTILINE |
                                      ES_AUTOVSCROLL | ES_WANTRETURN | WS_TABSTOP, 10, 10, 600, 200, main_h, None,
                                      hinst, None)
    ids["button"] = u32.CreateWindowExW(0, "BUTTON", "Count", WS_CHILD | WS_VISIBLE | WS_TABSTOP, 10, 220, 120, 34,
                                        main_h, None, hinst, None)
    ids["check"] = u32.CreateWindowExW(0, "BUTTON", "Remember", WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_AUTOCHECKBOX,
                                       150, 220, 160, 34, main_h, None, hinst, None)
    comctl.InitCommonControls()
    ids["slider"] = u32.CreateWindowExW(0, "msctls_trackbar32", "Volume", WS_CHILD | WS_VISIBLE | WS_TABSTOP,
                                        10, 270, 300, 40, main_h, None, hinst, None)
    u32.SendMessageW(ids["slider"], TBM_SETRANGE, 1, (100 << 16) | 0)
    u32.ShowWindow(main_h, 4)                       # SW_SHOWNOACTIVATE
    u32.SetFocus(ids["edit"])
    if pushy:                                       # (the first ShowWindow follows how it was started - not this one)
        u32.ShowWindow(main_h, 9)                   # SW_RESTORE
        u32.SetForegroundWindow(main_h)

    def rect(hw: int) -> list[int]:
        r = wintypes.RECT()
        u32.GetWindowRect(hw, ctypes.byref(r))
        return [r.left, r.top, r.right - r.left, r.bottom - r.top]

    print(json.dumps({"ready": True, "hwnd": main_h, "edit": rect(ids["edit"]), "button": rect(ids["button"]),
                      "check": rect(ids["check"]), "slider": rect(ids["slider"])}), flush=True)

    def reader() -> None:
        for line in sys.stdin:
            cmds.put(line.strip())
            u32.PostMessageW(main_h, WM_APP, 0, 0)

    threading.Thread(target=reader, daemon=True).start()
    msg = wintypes.MSG()
    while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        u32.TranslateMessage(ctypes.byref(msg))
        u32.DispatchMessageW(ctypes.byref(msg))


if __name__ == "__main__":
    main()
