"""把账号后台的浏览器窗口放进大o狗分发版的主窗口里显示（Windows）。

窗口还是原来那个浏览器、原来的登录资料，只是换了显示的位置，页面能看到的东西一点没变。
放不进去（用系统浏览器打开界面、系统不允许）就保持单独窗口，功能一样。
"""
from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from ctypes import wintypes

log = logging.getLogger("sph.dock")
host = 0                    # 主窗口句柄，run.py 填；0 = 不能放进来
_docks: dict[int, int] = {}  # 账号 id → 浏览器窗口句柄
_keep: set[int] = set()     # 正在发视频的窗口：不看时也不能藏（藏起来网页就停了，填写会卡住），只挪到看不见的地方
_AWAY = -20000
_crop: dict[int, bool] = {}  # 是不是 Chrome：它自己画标题栏，要裁掉；自带窗口只有边框
_SIDE, _TITLE = 7, 30        # Chrome 应用窗口的边框和标题栏（100% 缩放时的像素）
_lock = threading.RLock()
shown: int | None = None     # 正显示着哪个账号

GWL_STYLE, GWL_EXSTYLE = -16, -20
WS_CHILD, WS_POPUP, WS_VISIBLE = 0x40000000, 0x80000000, 0x10000000
_FRAME = 0x00C00000 | 0x00040000 | 0x00080000 | 0x00020000 | 0x00010000   # 标题栏、边框、系统菜单、最小化、最大化
WS_CLIPCHILDREN = 0x02000000
NOACTIVATE, FRAMECHANGED, SHOW, HIDE, ASYNC = 0x10, 0x20, 0x40, 0x80, 0x4000

if sys.platform == "win32":
    u = ctypes.WinDLL("user32", use_last_error=True)
    _PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    u.GetWindowLongPtrW.argtypes, u.GetWindowLongPtrW.restype = [wintypes.HWND, ctypes.c_int], ctypes.c_ssize_t
    u.SetWindowLongPtrW.argtypes, u.SetWindowLongPtrW.restype = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t], ctypes.c_ssize_t
    u.SetParent.argtypes, u.SetParent.restype = [wintypes.HWND, wintypes.HWND], wintypes.HWND
    u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    u.EnumWindows.argtypes = [_PROC, wintypes.LPARAM]
    u.IsWindow.argtypes = [wintypes.HWND]
    u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u.IsWindowVisible.argtypes = [wintypes.HWND]
    u.GetDpiForWindow.argtypes = [wintypes.HWND]
    u.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
    u.WindowFromPoint.argtypes, u.WindowFromPoint.restype = [wintypes.POINT], wintypes.HWND
    u.IsChild.argtypes = [wintypes.HWND, wintypes.HWND]
    u.GetAncestor.argtypes, u.GetAncestor.restype = [wintypes.HWND, wintypes.UINT], wintypes.HWND
    u.GetForegroundWindow.restype = u.GetFocus.restype = u.SetFocus.restype = wintypes.HWND
    u.SetFocus.argtypes = [wintypes.HWND]
    u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    u.GetAsyncKeyState.restype = ctypes.c_short
    g = ctypes.WinDLL("gdi32")
    g.CreateRectRgn.restype = wintypes.HRGN


def find(title: str = "", pid: int = 0) -> int:
    """按标题里的记号或进程号找顶层窗口。"""
    got = []

    def each(h, _):
        if pid:
            p = wintypes.DWORD()
            u.GetWindowThreadProcessId(h, ctypes.byref(p))
            hit = p.value == pid and u.IsWindowVisible(h)
        else:
            buf = ctypes.create_unicode_buffer(300)
            u.GetWindowTextW(h, buf, 300)
            hit = title in buf.value
        if hit:
            got.append(h)
        return True
    u.EnumWindows(_PROC(each), 0)
    return got[0] if got else 0


def attach(aid: int, hwnd: int, chrome: bool = True, keep: bool = False) -> bool:
    if not host or not hwnd:
        return False
    with _lock:
        old = u.GetWindowLongPtrW(hwnd, GWL_STYLE)
        u.SetWindowPos(hwnd, None, 0, 0, 0, 0, HIDE | NOACTIVATE | 0x1 | 0x2 | 0x4)
        u.SetWindowLongPtrW(hwnd, GWL_STYLE, (old & ~(_FRAME | WS_POPUP | WS_VISIBLE)) | WS_CHILD)
        if not u.SetParent(hwnd, host):
            log.warning("后台窗口放不进来，改用单独窗口：错误 %s", ctypes.get_last_error())
            u.SetWindowLongPtrW(hwnd, GWL_STYLE, old)
            u.ShowWindow(hwnd, 3)
            return False
        _docks[aid], _crop[aid] = hwnd, chrome
        if keep:
            _keep.add(aid)
            k = u.GetDpiForWindow(host) / 96
            u.SetWindowPos(hwnd, None, _AWAY, 0, round(1360 * k), round(860 * k), SHOW | NOACTIVATE | FRAMECHANGED | ASYNC)
        return True


def place(aid: int | None, x: int = 0, y: int = 0, w: int = 0, h: int = 0) -> None:
    """只显示 aid 的窗口，放在主窗口里的这个位置；其余的藏起来。aid=None 全部藏起来。"""
    global shown
    shown = aid
    with _lock:
        for a, hwnd in list(_docks.items()):
            if not u.IsWindow(hwnd):
                _docks.pop(a)
                _keep.discard(a)
            elif a == aid and w > 50 and h > 50:
                k = u.GetDpiForWindow(host) / 96
                s, t = round(_SIDE * k), round(_TITLE * k) if _crop.get(a) else 0
                u.SetWindowPos(hwnd, None, x - s, y - t, w + 2 * s, h + t + s, SHOW | NOACTIVATE | FRAMECHANGED | ASYNC)
                u.SetWindowRgn(hwnd, g.CreateRectRgn(s, t, s + w, t + h), True)
            elif a in _keep:
                u.SetWindowPos(hwnd, None, _AWAY, 0, 0, 0, SHOW | NOACTIVATE | 0x1 | 0x4 | ASYNC)
            else:
                u.SetWindowPos(hwnd, None, 0, 0, 0, 0, HIDE | NOACTIVATE | 0x1 | 0x2 | 0x4 | ASYNC)


def free(hwnd: int) -> None:
    """放不进来时：让它作为单独窗口显示。"""
    if hwnd:
        u.SetWindowPos(hwnd, None, 60, 40, 1360, 860, SHOW | 0x4)
        u.ShowWindow(hwnd, 3)


def _watch() -> None:
    """放进来的窗口是别的进程的，点它时系统不会把键盘交给它，要自己交一次，不然打不了字。"""
    down = False
    while host:
        time.sleep(0.03)
        _leave_alt_menu()
        now = bool(u.GetAsyncKeyState(1) & 0x8000)
        if now == down:
            continue
        down = now
        if now or not _docks:
            continue
        pt = wintypes.POINT()
        u.GetCursorPos(ctypes.byref(pt))
        hit = u.WindowFromPoint(pt)
        hwnd = next((h for h in list(_docks.values()) if h == hit or u.IsChild(h, hit)), 0)
        if hwnd and u.GetAncestor(u.GetForegroundWindow(), 2) == host:
            me = ctypes.windll.kernel32.GetCurrentThreadId()
            ts = {u.GetWindowThreadProcessId(x, None) for x in (hwnd, host)}
            for t in ts:
                u.AttachThreadInput(me, t, True)
            if not u.IsChild(hwnd, u.GetFocus()):
                u.SetFocus(hwnd)
            for t in ts:
                u.AttachThreadInput(me, t, False)


class _GUI(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), *((k, wintypes.HWND) for k in
                ("active", "focus", "capture", "menu", "move", "caret")), ("rc", wintypes.RECT)]


def _leave_alt_menu() -> None:
    """单独按 Alt / F10 会让主窗口进「窗口菜单」状态，界面这时点了会整个卡住，直到按 Esc。这里没有菜单，发现就退出来。
    真弹出了菜单（Alt+空格、右键标题栏）的不管。不要改成替换窗口过程：Python 回调要等 GIL，会和 pywebview 互相锁死。"""
    info = _GUI(cbSize=ctypes.sizeof(_GUI))
    if u.GetGUIThreadInfo(u.GetWindowThreadProcessId(host, None), ctypes.byref(info)) \
            and info.flags & 0x4 and not info.flags & 0x10 and info.menu == host:
        u.PostMessageW(host, 0x1F, 0, 0)   # WM_CANCELMODE


def start(main_window: int) -> None:
    global host
    host = main_window
    threading.Thread(target=_watch, name="dock-focus", daemon=True).start()


def docked(aid: int) -> bool:
    return aid in _docks


def drop(aid: int) -> None:
    with _lock:
        _docks.pop(aid, None)
        _keep.discard(aid)


def release_all() -> None:
    """主窗口要关了：先把浏览器窗口拿出来，不然会跟着被系统销毁，登录资料来不及写完。"""
    global host
    with _lock:
        for hwnd in _docks.values():
            if u.IsWindow(hwnd):
                u.ShowWindow(hwnd, 0)
                u.SetParent(hwnd, None)
        _docks.clear()
        _keep.clear()
    host = 0
