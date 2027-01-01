"""Opt-in capture of the active window's folder or document name on Windows.

Only the applications listed in APPLICATIONS are recorded. The window title of any
other application is never read. Nothing here sends data off this computer.
"""

import ctypes
import logging
import re
import sys
import threading
from collections.abc import Callable
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath
from typing import NamedTuple

from src.database.activity import ActivityStore, Span

LOGGER = logging.getLogger(__name__)

POLL_SECONDS = 5.0
IDLE_LIMIT_SECONDS = 300
RETENTION_DAYS = 14
MAX_LABEL = 120
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _name(value: str) -> str | None:
    """Keep a bare folder or document name, never a URL or a path."""
    value = value.strip().removeprefix("●").strip()
    if not value or "://" in value:
        return None
    return PureWindowsPath(value).name[:MAX_LABEL] or None


def _vscode(title: str) -> str | None:
    match = re.fullmatch(
        r"(?P<body>.+?) - Visual Studio Code(?: - Insiders)?(?: \[[^\]]+\])?", title
    )
    if not match:
        return None
    # The default title is "file - folder", plus "- profile" for a non-default profile.
    parts = match["body"].split(" - ")
    if len(parts) < 3:
        folder = parts[-1]
    elif re.search(r"\.[A-Za-z0-9]{1,8}$", parts[-2]):
        folder = parts[-1]
    else:
        folder = parts[-2]
    return _name(re.sub(r"(?: \(Workspace\)| \[[^\]]*\])+$", "", folder))


def _visual_studio(title: str) -> str | None:
    match = re.fullmatch(
        r"(?P<body>.+?) - Microsoft Visual Studio(?: Preview)?(?: \(Administrator\))?", title
    )
    if not match:
        return None
    solution = match["body"].split(" - ")[-1]
    return _name(re.sub(r" \((?:Running|Debugging|Wird ausgeführt|Wird gedebuggt)\)$", "", solution))


def _jetbrains(title: str) -> str | None:
    project, separator, _ = title.partition(" – ")
    return _name(re.sub(r" \[[^\]]*\]$", "", project)) if separator else None


OFFICE_STATUS = re.compile(
    r"compatibility mode|read-only|protected view|autorecovered|repaired|shared"
    r"|saved(?: to .*)?|saving.*|last saved.*|kompatibilitätsmodus|schreibgeschützt"
    r"|geschützte ansicht|gespeichert.*|wiederhergestellt|repariert",
    re.IGNORECASE,
)


def _office(application: str) -> Callable[[str], str | None]:
    def parse(title: str) -> str | None:
        match = re.fullmatch(rf"(?P<body>.+?)\s+[-–]\s+{application}", title)
        if not match:
            return None
        parts = re.split(r"\s+[-–—]\s+", match["body"])
        while len(parts) > 1 and OFFICE_STATUS.fullmatch(parts[-1]):
            parts.pop()
        return _name(re.sub(r"(?:\s*\[[^\]]*\])+$", "", " - ".join(parts)))

    return parse


def _acrobat(title: str) -> str | None:
    match = re.fullmatch(
        r"(?P<body>.+?) - Adobe Acrobat(?: Reader| Pro| Standard)?(?: DC)?(?: \([^)]*\))?", title
    )
    return _name(match["body"]) if match else None


def _autocad(title: str) -> str | None:
    match = re.fullmatch(r"(?:Autodesk )?AutoCAD[^\[]*\[(?P<body>[^\[\]]+)\]", title)
    return _name(match["body"]) if match else None


APPLICATIONS: dict[str, tuple[str, Callable[[str], str | None]]] = {
    "code.exe": ("VS Code", _vscode),
    "code - insiders.exe": ("VS Code", _vscode),
    "devenv.exe": ("Visual Studio", _visual_studio),
    "pycharm64.exe": ("PyCharm", _jetbrains),
    "idea64.exe": ("IntelliJ IDEA", _jetbrains),
    "rider64.exe": ("Rider", _jetbrains),
    "webstorm64.exe": ("WebStorm", _jetbrains),
    "winword.exe": ("Word", _office("Word")),
    "excel.exe": ("Excel", _office("Excel")),
    "powerpnt.exe": ("PowerPoint", _office("PowerPoint")),
    "acrobat.exe": ("Acrobat", _acrobat),
    "acrord32.exe": ("Acrobat", _acrobat),
    "acad.exe": ("AutoCAD", _autocad),
}


class Sample(NamedTuple):
    idle_seconds: float
    # (application, folder or document name); None for anything not recorded.
    window: tuple[str, str] | None


def parse_window(process: str, title: str) -> tuple[str, str] | None:
    """An unrecognised title is recorded as the application alone, never verbatim."""
    known = APPLICATIONS.get(process.casefold())
    if known is None:
        return None
    application, parse = known
    return application, parse(title.strip()) or ""


class _LastInput(ctypes.Structure):
    _fields_ = [("size", wintypes.UINT), ("tick", wintypes.DWORD)]


def sample_windows() -> Sample:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetLastInputInfo.argtypes = [ctypes.POINTER(_LastInput)]
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    kernel32.GetTickCount.restype = wintypes.DWORD
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    last = _LastInput(size=ctypes.sizeof(_LastInput))
    idle = 0.0
    if user32.GetLastInputInfo(ctypes.byref(last)):
        # The tick counter wraps, so the difference has to be unsigned.
        idle = ((kernel32.GetTickCount() - last.tick) & 0xFFFFFFFF) / 1000

    window = user32.GetForegroundWindow()
    if not window:
        return Sample(idle, None)
    process_id = wintypes.DWORD()
    user32.GetWindowThreadProcessId(window, ctypes.byref(process_id))
    process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, process_id.value)
    if not process:
        return Sample(idle, None)
    try:
        image = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(image))
        if not kernel32.QueryFullProcessImageNameW(process, 0, image, ctypes.byref(size)):
            return Sample(idle, None)
    finally:
        kernel32.CloseHandle(process)
    executable = PureWindowsPath(image.value).name
    if executable.casefold() not in APPLICATIONS:
        return Sample(idle, None)
    title = ctypes.create_unicode_buffer(user32.GetWindowTextLengthW(window) + 1)
    user32.GetWindowTextW(window, title, len(title))
    return Sample(idle, parse_window(executable, title.value))


class SessionRecorder:
    """Turns periodic samples into sessions. Time between two samples goes to the first."""

    def __init__(self, store: ActivityStore, max_gap: timedelta):
        self.store = store
        self.max_gap = max_gap
        self.window: tuple[str, str] | None = None
        self.session_id = 0
        self.started = self.seen = datetime.min.replace(tzinfo=timezone.utc)

    def observe(self, now: datetime, sample: Sample) -> None:
        if self.window and not timedelta(0) <= now - self.seen <= self.max_gap:
            self.window = None  # The computer slept or the clock moved.
        if sample.idle_seconds >= IDLE_LIMIT_SECONDS:
            if self.window:
                last_input = now - timedelta(seconds=sample.idle_seconds)
                self.store.set_end(self.session_id, max(self.started, min(self.seen, last_input)))
                self.window = None
            return
        if self.window:
            if not self.store.set_end(self.session_id, now):
                self.window = None
            elif sample.window == self.window:
                self.seen = now
                return
        self.window = sample.window
        if self.window:
            self.session_id = self.store.add(*self.window, now)
            self.started = self.seen = now


PREFERENCES = ("enabled", "paused", "use_in_proposals")


def _prune(store: ActivityStore, now: datetime) -> None:
    store.delete_sessions(ended_before=now - timedelta(days=RETENTION_DAYS))


class ActivityWatcher:
    """Owns the capture thread and the stored opt-in and pause choices."""

    def __init__(
        self, database_path: Callable[[], Path], *,
        sample: Callable[[], Sample] = sample_windows,
        interval: float = POLL_SECONDS, supported: bool = sys.platform == "win32",
    ):
        self.database_path = database_path
        self.sample = sample
        self.interval = interval
        self.supported = supported
        self.last_error: str | None = None
        self.paused = False
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._closed = False

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _preferences(self) -> dict[str, bool]:
        path = self.database_path()
        # No database exists until the user turns capture on.
        if not path.is_file():
            return dict.fromkeys(PREFERENCES, False)
        with ActivityStore(path) as store:
            _prune(store, datetime.now(timezone.utc))
            return {name: store.preference(name) for name in PREFERENCES}

    def status(self) -> dict:
        return {
            "supported": self.supported, **self._preferences(),
            "running": self.running, "last_error": self.last_error,
        }

    def configure(
        self, *, enabled: bool, paused: bool, use_in_proposals: bool | None = None
    ) -> None:
        values = {"enabled": enabled, "paused": paused}
        if use_in_proposals is not None:
            values["use_in_proposals"] = use_in_proposals
        with self._lock:
            path = self.database_path()
            if enabled or use_in_proposals or path.is_file():
                with ActivityStore(path) as store:
                    store.set_preferences(**values)
            self.paused = enabled and paused
            self._apply(enabled and not paused)

    def resume(self) -> None:
        """Continue capturing after a restart, if the user had turned it on."""
        with self._lock:
            preferences = self._preferences()
            self.paused = preferences["enabled"] and preferences["paused"]
            self._apply(preferences["enabled"] and not preferences["paused"])

    def close(self) -> None:
        with self._lock:
            self._apply(False)
            self._closed = True

    def spans(self, start: datetime, end: datetime) -> list[Span]:
        path = self.database_path()
        if not path.is_file():
            return []
        with ActivityStore(path) as store:
            return store.spans(start, end)

    def delete(self) -> None:
        path = self.database_path()
        if path.is_file():
            with ActivityStore(path) as store:
                store.delete_sessions()

    def _apply(self, run: bool) -> None:
        run = run and self.supported and not self._closed
        if run and not self.running:
            self._stop = threading.Event()
            self.last_error = None
            self._thread = threading.Thread(
                target=self._record, args=(self.database_path(), self._stop),
                name="activity-watcher", daemon=True,
            )
            self._thread.start()
        elif not run and self._thread is not None:
            self._stop.set()
            self._thread.join()
            self._thread = None

    def _record(self, path: Path, stop: threading.Event) -> None:
        try:
            with ActivityStore(path) as store:
                recorder = SessionRecorder(store, timedelta(seconds=self.interval * 3))
                pruned = datetime.min.replace(tzinfo=timezone.utc)
                while True:
                    try:
                        now = datetime.now(timezone.utc)
                        if now - pruned >= timedelta(hours=1):
                            _prune(store, now)
                            pruned = now
                        recorder.observe(now, self.sample())
                        self.last_error = None
                    except Exception as exc:
                        self._failed(exc)
                    if stop.wait(self.interval):
                        return
        except Exception as exc:
            self._failed(exc)

    def _failed(self, error: Exception) -> None:
        # Report the type only: the message could contain a window title.
        self.last_error = type(error).__name__
        LOGGER.warning("Activity capture failed (%s)", self.last_error)
