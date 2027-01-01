import sys
import threading
import uuid
from types import SimpleNamespace

import pytest

from src.integrations import startup
from src.integrations.tray import (
    STATES, WM_LBUTTONUP, WM_TRAY, TrayIcon, capture_state, menu_items,
)

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Requires Windows")


@pytest.mark.parametrize("running,paused,error,state,actions", [
    (True, False, None, "recording", ["open", "pause", "exit"]),
    (True, False, "OSError", "error", ["open", "pause", "exit"]),
    (False, True, None, "paused", ["open", "resume", "exit"]),
    (False, False, None, "off", ["open", "exit"]),
])
def test_tray_menu_follows_the_capture_state(running, paused, error, state, actions):
    watcher = SimpleNamespace(running=running, paused=paused, last_error=error)
    assert capture_state(watcher) == state
    assert state in STATES
    assert [item[0] for item in menu_items(state) if item] == actions


def test_tray_click_runs_the_open_action_and_stop_ends_the_thread():
    opened = threading.Event()
    tray = TrayIcon(lambda: "off", {"open": opened.set})
    assert tray.start()
    try:
        tray._api.post_message(tray.window, WM_TRAY, 0, WM_LBUTTONUP)
        assert opened.wait(timeout=5)
    finally:
        thread = tray._thread
        tray.stop()
    assert not thread.is_alive()
    assert tray.window is None and not tray.visible


@pytest.fixture
def registry_keys(monkeypatch):
    import winreg

    base = rf"Software\TimesheetAssistantTests\{uuid.uuid4().hex}"
    monkeypatch.setattr(startup, "RUN_KEY", rf"{base}\Run")
    monkeypatch.setattr(startup, "APPROVED_KEY", rf"{base}\Approved")
    monkeypatch.setattr(startup, "startup_mode", lambda: "registry")
    yield base
    for key in (rf"{base}\Run", rf"{base}\Approved", base, r"Software\TimesheetAssistantTests"):
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
        except OSError:
            pass


def test_start_with_windows_writes_and_removes_the_run_entry(registry_keys):
    import winreg

    assert startup.startup_status() == {"mode": "registry", "enabled": False, "blocked": False}
    startup.set_startup(True)
    assert startup.startup_status()["enabled"]
    assert startup._read(startup.RUN_KEY).endswith("--background")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, startup.APPROVED_KEY) as handle:
        winreg.SetValueEx(handle, startup.VALUE_NAME, 0, winreg.REG_BINARY, b"\x03" + bytes(11))
    assert startup.startup_status()["blocked"]
    startup.set_startup(False)
    startup.set_startup(False)
    assert not startup.startup_status()["enabled"]


def test_running_from_source_cannot_register_startup():
    assert startup.startup_status()["mode"] == "unsupported"
    with pytest.raises(ValueError):
        startup.set_startup(True)
