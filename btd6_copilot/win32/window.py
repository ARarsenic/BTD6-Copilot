"""Win32 window identity, physical coordinates, and one-shot input."""

import ctypes as c
from contextlib import contextmanager
from ctypes import wintypes as w
from dataclasses import dataclass
from pathlib import PureWindowsPath
import sys


@dataclass(frozen=True)
class Identity:
    hwnd: int
    pid: int
    executable: str
    created: int


@dataclass(frozen=True)
class Geometry:
    client: tuple[int, int, int, int]
    window: tuple[int, int, int, int]
    extended: tuple[int, int, int, int] | None
    monitor: int
    dpi: int
    minimized: bool
    visible: bool


ULONG_PTR = c.c_size_t


class LastInput(c.Structure):
    _fields_ = [("size", w.UINT), ("tick", w.DWORD)]


class MouseInput(c.Structure):
    _fields_ = [("dx", w.LONG), ("dy", w.LONG), ("data", w.DWORD),
                ("flags", w.DWORD), ("time", w.DWORD), ("extra", ULONG_PTR)]


class KeyboardInput(c.Structure):
    _fields_ = [("vk", w.WORD), ("scan", w.WORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("extra", ULONG_PTR)]


class InputData(c.Union):
    _fields_ = [("mouse", MouseInput), ("keyboard", KeyboardInput)]


class Input(c.Structure):
    _fields_ = [("kind", w.DWORD), ("data", InputData)]


class Windows:
    def __init__(self):
        if sys.platform != "win32":
            raise RuntimeError("Live probes require Windows.")
        user = c.WinDLL("user32", use_last_error=True)
        kernel = c.WinDLL("kernel32", use_last_error=True)
        dwm = c.WinDLL("dwmapi", use_last_error=True)

        def bind(dll, name, result, *args):
            fn = getattr(dll, name)
            fn.restype, fn.argtypes = result, args
            setattr(self, name, fn)

        bind(user, "SetProcessDpiAwarenessContext", w.BOOL, w.HANDLE)
        bind(user, "GetThreadDpiAwarenessContext", w.HANDLE)
        bind(user, "AreDpiAwarenessContextsEqual", w.BOOL, w.HANDLE, w.HANDLE)
        if not self.SetProcessDpiAwarenessContext(-4):
            if not self.AreDpiAwarenessContextsEqual(self.GetThreadDpiAwarenessContext(), -4):
                raise c.WinError(c.get_last_error())
        self.enum_proc = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        bind(user, "EnumWindows", w.BOOL, self.enum_proc, w.LPARAM)
        bind(user, "IsWindowVisible", w.BOOL, w.HWND)
        bind(user, "IsIconic", w.BOOL, w.HWND)
        bind(user, "GetWindowThreadProcessId", w.DWORD, w.HWND, c.POINTER(w.DWORD))
        bind(user, "GetWindowTextW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
        bind(user, "GetForegroundWindow", w.HWND)
        bind(user, "SetForegroundWindow", w.BOOL, w.HWND)
        bind(user, "GetAncestor", w.HWND, w.HWND, w.UINT)
        bind(user, "WindowFromPoint", w.HWND, w.POINT)
        bind(user, "GetCursorPos", w.BOOL, c.POINTER(w.POINT))
        bind(user, "SetCursorPos", w.BOOL, c.c_int, c.c_int)
        bind(user, "GetClientRect", w.BOOL, w.HWND, c.POINTER(w.RECT))
        bind(user, "GetWindowRect", w.BOOL, w.HWND, c.POINTER(w.RECT))
        bind(user, "ClientToScreen", w.BOOL, w.HWND, c.POINTER(w.POINT))
        bind(user, "MonitorFromWindow", w.HMONITOR, w.HWND, w.DWORD)
        bind(user, "GetDpiForWindow", w.UINT, w.HWND)
        bind(user, "GetAsyncKeyState", w.SHORT, c.c_int)
        bind(user, "GetLastInputInfo", w.BOOL, c.POINTER(LastInput))
        bind(kernel, "GetTickCount", w.DWORD)
        bind(user, "RegisterHotKey", w.BOOL, w.HWND, c.c_int, w.UINT, w.UINT)
        bind(user, "UnregisterHotKey", w.BOOL, w.HWND, c.c_int)
        bind(user, "PeekMessageW", w.BOOL, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
        bind(user, "MapVirtualKeyW", w.UINT, w.UINT, w.UINT)
        bind(user, "SendInput", w.UINT, w.UINT, c.POINTER(Input), c.c_int)
        bind(kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        bind(kernel, "CloseHandle", w.BOOL, w.HANDLE)
        bind(kernel, "QueryFullProcessImageNameW", w.BOOL,
             w.HANDLE, w.DWORD, w.LPWSTR, c.POINTER(w.DWORD))
        bind(kernel, "GetProcessTimes", w.BOOL, w.HANDLE, *([c.POINTER(w.FILETIME)] * 4))
        bind(dwm, "DwmGetWindowAttribute", w.LONG, w.HWND, w.DWORD, w.LPVOID, w.DWORD)

    def identity(self, hwnd):
        pid = w.DWORD()
        if not self.GetWindowThreadProcessId(hwnd, c.byref(pid)):
            return None
        handle = self.OpenProcess(0x1000, False, pid.value)
        if not handle:
            return None
        try:
            path = c.create_unicode_buffer(32768)
            size = w.DWORD(len(path))
            times = [w.FILETIME() for _ in range(4)]
            if not self.QueryFullProcessImageNameW(handle, 0, path, c.byref(size)):
                return None
            if not self.GetProcessTimes(handle, *(c.byref(t) for t in times)):
                return None
            created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            return Identity(hwnd, pid.value, path.value, created)
        finally:
            self.CloseHandle(handle)

    def windows(self, executable):
        matches = []

        @self.enum_proc
        def visit(hwnd, _):
            if self.IsWindowVisible(hwnd):
                identity = self.identity(hwnd)
                if identity and PureWindowsPath(identity.executable).name.casefold() == executable.casefold():
                    title = c.create_unicode_buffer(512)
                    self.GetWindowTextW(hwnd, title, len(title))
                    matches.append((identity, title.value))
            return True

        c.set_last_error(0)
        if not self.EnumWindows(visit, 0):
            error = c.get_last_error()
            if error:
                raise c.WinError(error)
            raise RuntimeError("Cannot enumerate this Windows desktop. Run in the interactive game session.")
        return matches

    def geometry(self, hwnd):
        client, outer, extended = w.RECT(), w.RECT(), w.RECT()
        origin = w.POINT()
        if not (self.GetClientRect(hwnd, c.byref(client))
                and self.ClientToScreen(hwnd, c.byref(origin))
                and self.GetWindowRect(hwnd, c.byref(outer))):
            raise c.WinError(c.get_last_error())
        has_extended = self.DwmGetWindowAttribute(hwnd, 9, c.byref(extended), c.sizeof(extended)) == 0
        monitor = self.MonitorFromWindow(hwnd, 2)
        dpi = self.GetDpiForWindow(hwnd)
        if not monitor or not dpi:
            raise RuntimeError("Window no longer has a monitor/DPI.")
        return Geometry(
            (origin.x, origin.y, origin.x + client.right, origin.y + client.bottom),
            rect_tuple(outer), rect_tuple(extended) if has_extended else None, monitor, dpi,
            bool(self.IsIconic(hwnd)), bool(self.IsWindowVisible(hwnd)),
        )

    def foreground(self):
        return self.GetForegroundWindow()

    def pressed(self, vk):
        return bool(self.GetAsyncKeyState(vk) & 0x8000)

    def idle_ms(self):
        info = LastInput(c.sizeof(LastInput), 0)
        if not self.GetLastInputInfo(c.byref(info)):
            return 0
        return (self.GetTickCount() - info.tick) & 0xffffffff

    @contextmanager
    def quick_sl_hotkey(self):
        if not self.RegisterHotKey(None, 1, 0x4000, 0x78):  # MOD_NOREPEAT, F9
            raise RuntimeError("Cannot register F9. Check whether another Guardian is running.")
        try:
            yield
        finally:
            self.UnregisterHotKey(None, 1)

    def take_quick_sl(self):
        msg = w.MSG()
        pressed = False
        while self.PeekMessageW(c.byref(msg), None, 0x312, 0x312, 1):  # WM_HOTKEY, PM_REMOVE
            pressed |= msg.wParam == 1
        return pressed

    def click_hits(self, hwnd, x, y):
        cursor = w.POINT()
        return (
            self.GetCursorPos(c.byref(cursor)) and (cursor.x, cursor.y) == (x, y)
            and self.GetAncestor(self.WindowFromPoint(cursor), 2) == hwnd
        )

    def send_pair(self, click):
        if click:
            down = Input(0, InputData(mouse=MouseInput(flags=0x0002)))
            up = Input(0, InputData(mouse=MouseInput(flags=0x0004)))
        else:
            scan = self.MapVirtualKeyW(0x1B, 0)
            if not scan:
                raise RuntimeError("Could not map Escape to a scan code.")
            down = Input(1, InputData(keyboard=KeyboardInput(scan=scan, flags=0x0008)))
            up = Input(1, InputData(keyboard=KeyboardInput(scan=scan, flags=0x000A)))
        c.set_last_error(0)
        sent = self.SendInput(2, (Input * 2)(down, up), c.sizeof(Input))
        result = {"sent": sent, "winerror": c.get_last_error()}
        if sent == 1:
            result["release_sent"] = self.SendInput(1, c.byref(up), c.sizeof(Input))
        return result


def rect_tuple(rect):
    return rect.left, rect.top, rect.right, rect.bottom


def client_crop(width, height, geometry):
    """Infer crop only when all matching Win32 bounds imply the same result."""
    if geometry.minimized or not geometry.visible:
        return None
    left, top, right, bottom = geometry.client
    candidates = set()
    for bounds in (geometry.client, geometry.extended, geometry.window):
        if bounds is None:
            continue
        x0, y0, x1, y1 = bounds
        if (x1 - x0, y1 - y0) == (width, height) and x0 <= left < right <= x1 and y0 <= top < bottom <= y1:
            candidates.add((left - x0, top - y0, right - x0, bottom - y0))
    return next(iter(candidates)) if len(candidates) == 1 else None
