"""Notification-area icon of the Windows desktop launcher, showing whether activity is recorded."""

import ctypes
import logging
import math
import threading
import time
from collections.abc import Callable
from ctypes import wintypes

LOGGER = logging.getLogger(__name__)

TITLE = "Timesheet Assistant"
# state: (icon colour, tooltip)
STATES = {
    "recording": (0xD93F3F, f"{TITLE}: recording activity"),
    "paused": (0xE0951E, f"{TITLE}: activity capture paused"),
    "off": (0x5159D8, f"{TITLE}: activity capture off"),
    "error": (0x7A8291, f"{TITLE}: activity capture is failing"),
}
ANNOUNCEMENT = "Activity capture is on. Use this icon in the notification area to pause or exit."
REFRESH_MILLISECONDS = 2000

WM_DESTROY, WM_CLOSE, WM_TIMER, WM_NULL = 0x0002, 0x0010, 0x0113, 0x0000
WM_LBUTTONUP, WM_RBUTTONUP, NIN_BALLOONUSERCLICK = 0x0202, 0x0205, 0x0405
WM_TRAY = 0x8001  # WM_APP + 1
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 1, 2, 4, 16
MF_STRING, MF_SEPARATOR = 0x0, 0x800
TPM_RIGHTBUTTON, TPM_RETURNCMD = 0x2, 0x100
SM_CXSMICON = 49

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class _WindowClass(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON), ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class _NotifyIconData(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD), ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT), ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD), ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


def _function(library, name: str, result, *arguments):
    function = getattr(library, name)
    function.restype, function.argtypes = result, arguments
    return function


class _Windows:
    def __init__(self):
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        B, H, U, W, L = wintypes.BOOL, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        M, I = wintypes.HMENU, ctypes.c_int
        self.module = _function(kernel32, "GetModuleHandleW", wintypes.HMODULE, wintypes.LPCWSTR)
        self.register_class = _function(user32, "RegisterClassExW", wintypes.ATOM, ctypes.POINTER(_WindowClass))
        self.unregister_class = _function(user32, "UnregisterClassW", B, wintypes.LPCWSTR, wintypes.HINSTANCE)
        self.create_window = _function(
            user32, "CreateWindowExW", H, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
            wintypes.DWORD, I, I, I, I, H, M, wintypes.HINSTANCE, wintypes.LPVOID,
        )
        self.destroy_window = _function(user32, "DestroyWindow", B, H)
        self.default_proc = _function(user32, "DefWindowProcW", LRESULT, H, U, W, L)
        self.register_message = _function(user32, "RegisterWindowMessageW", U, wintypes.LPCWSTR)
        self.get_message = _function(user32, "GetMessageW", B, ctypes.POINTER(wintypes.MSG), H, U, U)
        self.translate = _function(user32, "TranslateMessage", B, ctypes.POINTER(wintypes.MSG))
        self.dispatch = _function(user32, "DispatchMessageW", LRESULT, ctypes.POINTER(wintypes.MSG))
        self.post_message = _function(user32, "PostMessageW", B, H, U, W, L)
        self.post_quit = _function(user32, "PostQuitMessage", None, I)
        self.set_timer = _function(user32, "SetTimer", W, H, W, U, ctypes.c_void_p)
        self.metrics = _function(user32, "GetSystemMetrics", I, I)
        self.create_icon = _function(
            user32, "CreateIcon", wintypes.HICON, wintypes.HINSTANCE, I, I,
            wintypes.BYTE, wintypes.BYTE, ctypes.c_void_p, ctypes.c_void_p,
        )
        self.destroy_icon = _function(user32, "DestroyIcon", B, wintypes.HICON)
        self.create_menu = _function(user32, "CreatePopupMenu", M)
        self.append_menu = _function(user32, "AppendMenuW", B, M, U, W, wintypes.LPCWSTR)
        self.default_item = _function(user32, "SetMenuDefaultItem", B, M, U, U)
        self.track_menu = _function(user32, "TrackPopupMenu", B, M, U, I, I, I, H, ctypes.c_void_p)
        self.destroy_menu = _function(user32, "DestroyMenu", B, M)
        self.cursor = _function(user32, "GetCursorPos", B, ctypes.POINTER(wintypes.POINT))
        self.foreground = _function(user32, "SetForegroundWindow", B, H)
        self.notify = _function(
            shell32, "Shell_NotifyIconW", B, wintypes.DWORD, ctypes.POINTER(_NotifyIconData)
        )


def capture_state(watcher) -> str:
    if watcher.running:
        return "error" if watcher.last_error else "recording"
    return "paused" if watcher.paused else "off"


def menu_items(state: str) -> list[tuple[str, str] | None]:
    """(action, label) pairs; None is a separator."""
    items: list[tuple[str, str] | None] = [("open", "Open dashboard")]
    if state in ("recording", "error"):
        items.append(("pause", "Pause recording"))
    elif state == "paused":
        items.append(("resume", "Resume recording"))
    return [*items, None, ("exit", "Exit")]


def _icon_pixels(state: str, size: int) -> ctypes.Array:
    colour = 0xFF000000 | STATES[state][0]
    pixels = (ctypes.c_uint32 * (size * size))()
    middle = (size - 1) / 2
    for y in range(size):
        for x in range(size):
            dx, dy = (x - middle) / size, (y - middle) / size
            distance = math.hypot(dx, dy)
            if distance > 0.5:
                continue
            mark = (
                (state == "recording" and distance < 0.17)
                or (state == "paused" and 0.07 < abs(dx) < 0.2 and abs(dy) < 0.23)
            )
            pixels[y * size + x] = 0xFFFFFFFF if mark else colour
    return pixels


class TrayIcon:
    """Runs on its own thread, because Windows delivers clicks to the thread owning the window."""

    def __init__(
        self, state: Callable[[], str], actions: dict[str, Callable[[], None]], *,
        announce: bool = False,
    ):
        self.state = state
        self.actions = actions
        self.announce = announce
        self.window = None
        self.visible = False
        self._shown: str | None = None
        self._opened = 0.0
        self._icons: dict[str, int] = {}
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        self._thread = threading.Thread(target=self._run, name="tray-icon", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=10)
        return self.window is not None

    def stop(self) -> None:
        if self._thread is None:
            return
        if self.window is not None:
            self._api.post_message(self.window, WM_CLOSE, 0, 0)
        self._thread.join(timeout=10)
        self._thread = None

    def _run(self) -> None:
        try:
            self._api = api = _Windows()
            instance = api.module(None)
            name = f"TimesheetAssistantTray{id(self)}"
            procedure = WNDPROC(self._procedure)
            window_class = _WindowClass(
                cbSize=ctypes.sizeof(_WindowClass), lpfnWndProc=procedure,
                hInstance=instance, lpszClassName=name,
            )
            # Explorer sends this when it restarts, after which icons must be added again.
            self._taskbar_created = api.register_message("TaskbarCreated")
            if not api.register_class(ctypes.byref(window_class)):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                # A hidden top-level window: message-only windows miss TaskbarCreated.
                window = api.create_window(0, name, TITLE, 0, 0, 0, 0, 0, None, None, instance, None)
                if not window:
                    raise ctypes.WinError(ctypes.get_last_error())
                self.window = window
                self._refresh()
                api.set_timer(window, 1, REFRESH_MILLISECONDS, None)
                self._ready.set()
                message = wintypes.MSG()
                while api.get_message(ctypes.byref(message), None, 0, 0) > 0:
                    api.translate(ctypes.byref(message))
                    api.dispatch(ctypes.byref(message))
            finally:
                self.window = None
                for icon in self._icons.values():
                    api.destroy_icon(icon)
                self._icons.clear()
                api.unregister_class(name, instance)
        except Exception as exc:
            LOGGER.error("The notification-area icon failed (%s)", type(exc).__name__)
        finally:
            self._ready.set()

    def _procedure(self, window, message, wparam, lparam):
        try:
            if message == WM_TRAY:
                if lparam == WM_RBUTTONUP:
                    self._menu(window)
                elif lparam in (WM_LBUTTONUP, NIN_BALLOONUSERCLICK):
                    # A double click arrives as two clicks; open one tab.
                    if time.monotonic() - self._opened > 1:
                        self._opened = time.monotonic()
                        self._invoke("open")
                return 0
            if message == WM_TIMER:
                self._refresh()
                return 0
            if message == self._taskbar_created:
                self.visible = False
                self._refresh()
                return 0
            if message == WM_CLOSE:
                self._api.destroy_window(window)
                return 0
            if message == WM_DESTROY:
                if self.visible:
                    self._api.notify(NIM_DELETE, ctypes.byref(self._data(window, 0)))
                    self.visible = False
                self._api.post_quit(0)
                return 0
        except Exception as exc:
            LOGGER.error("The notification-area icon failed (%s)", type(exc).__name__)
            return 0
        return self._api.default_proc(window, message, wparam, lparam)

    def _data(self, window, flags: int) -> _NotifyIconData:
        return _NotifyIconData(cbSize=ctypes.sizeof(_NotifyIconData), hWnd=window, uID=1, uFlags=flags)

    def _icon(self, state: str) -> int:
        if state not in self._icons:
            size = self._api.metrics(SM_CXSMICON) or 16
            mask = (ctypes.c_ubyte * ((size + 15) // 16 * 2 * size))()
            icon = self._api.create_icon(None, size, size, 1, 32, mask, _icon_pixels(state, size))
            if not icon:
                raise ctypes.WinError(ctypes.get_last_error())
            self._icons[state] = icon
        return self._icons[state]

    def _refresh(self) -> None:
        state = self.state()
        if self.visible and state == self._shown:
            return
        data = self._data(self.window, NIF_MESSAGE | NIF_ICON | NIF_TIP)
        data.uCallbackMessage = WM_TRAY
        data.hIcon = self._icon(state)
        data.szTip = STATES[state][1]
        if self.announce and state == "recording":
            data.uFlags |= NIF_INFO
            data.szInfoTitle, data.szInfo = TITLE, ANNOUNCEMENT
        # Adding fails while the taskbar is not ready yet; the timer tries again.
        if self._api.notify(NIM_MODIFY if self.visible else NIM_ADD, ctypes.byref(data)):
            self.visible, self._shown = True, state
            self.announce = False
        else:
            self.visible = False

    def _menu(self, window) -> None:
        api = self._api
        menu = api.create_menu()
        if not menu:
            return
        try:
            commands = {}
            for number, item in enumerate(menu_items(self.state()), start=1):
                if item is None:
                    api.append_menu(menu, MF_SEPARATOR, 0, None)
                    continue
                commands[number] = item[0]
                api.append_menu(menu, MF_STRING, number, item[1])
            api.default_item(menu, 1, 1)
            point = wintypes.POINT()
            api.cursor(ctypes.byref(point))
            # Without these two calls the menu does not close when clicking elsewhere.
            api.foreground(window)
            chosen = api.track_menu(
                menu, TPM_RIGHTBUTTON | TPM_RETURNCMD, point.x, point.y, 0, window, None
            )
            api.post_message(window, WM_NULL, 0, 0)
        finally:
            api.destroy_menu(menu)
        if chosen in commands:
            self._invoke(commands[chosen])

    def _invoke(self, action: str) -> None:
        try:
            self.actions[action]()
        except Exception as exc:
            LOGGER.error("Tray action %s failed (%s)", action, type(exc).__name__)
            data = self._data(self.window, NIF_INFO)
            data.szInfoTitle = TITLE
            data.szInfo = "That did not work. Open the dashboard from the Start menu and try there."
            self._api.notify(NIM_MODIFY, ctypes.byref(data))
        self._refresh()
