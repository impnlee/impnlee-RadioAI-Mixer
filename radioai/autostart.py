"""Start with Windows support (current user, HKCU Run key)."""
from __future__ import annotations

import sys
from pathlib import Path

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_VALUE = "RadioAIMixer"


def startup_command() -> str:
    """Command Windows starts at sign-in: the exe, or pythonw + run.py in source mode."""
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}"'
    exe = Path(sys.executable).resolve()
    pyw = exe.with_name("pythonw.exe")
    launcher = pyw if pyw.exists() else exe
    root = Path(__file__).resolve().parent.parent
    return f'"{launcher}" "{root / "run.py"}"'


def is_enabled() -> bool:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, APP_VALUE)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False
    except ImportError:
        return False


def set_enabled(enabled: bool) -> None:
    """Add or remove the current-user Windows startup entry."""
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, APP_VALUE, 0, winreg.REG_SZ, startup_command())
        else:
            try:
                winreg.DeleteValue(key, APP_VALUE)
            except FileNotFoundError:
                pass


def sync_setting(enabled: bool) -> None:
    """Keep the registry entry in line with the saved setting and current exe path."""
    if enabled:
        set_enabled(True)
    elif is_enabled():
        set_enabled(False)
