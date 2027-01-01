"""Start with Windows: a Run entry for the portable build, a startup task for the MSIX package."""

import ctypes
import os
import subprocess
import sys
from ctypes import wintypes

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
# Task Manager records here that the user switched a Run entry off.
APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
VALUE_NAME = "TimesheetAssistant"
APPMODEL_ERROR_NO_PACKAGE = 15700


def _packaged() -> bool:
    length = wintypes.UINT(0)
    kernel32 = ctypes.WinDLL("kernel32")
    return kernel32.GetCurrentPackageFullName(ctypes.byref(length), None) != APPMODEL_ERROR_NO_PACKAGE


def startup_mode() -> str:
    """"package" (Windows Settings owns the switch), "registry", or "unsupported" from source."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return "unsupported"
    return "package" if _packaged() else "registry"


def _command() -> str:
    return subprocess.list2cmdline([sys.executable, "--background"])


def _read(key: str):
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as handle:
            return winreg.QueryValueEx(handle, VALUE_NAME)[0]
    except FileNotFoundError:
        return None


def startup_status() -> dict:
    mode = startup_mode()
    if mode != "registry":
        return {"mode": mode, "enabled": None, "blocked": False}
    approval = _read(APPROVED_KEY)
    return {
        "mode": mode,
        "enabled": _read(RUN_KEY) == _command(),
        "blocked": bool(approval) and bool(approval[0] & 1),
    }


def set_startup(enabled: bool) -> None:
    if startup_mode() != "registry":
        raise ValueError("Start with Windows cannot be changed here for this installation")
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as handle:
        if enabled:
            winreg.SetValueEx(handle, VALUE_NAME, 0, winreg.REG_SZ, _command())
            return
        try:
            winreg.DeleteValue(handle, VALUE_NAME)
        except FileNotFoundError:
            pass


def open_startup_settings() -> None:
    if startup_mode() != "package":
        raise ValueError("Windows startup settings are only used by the installed package")
    os.startfile("ms-settings:startupapps")
