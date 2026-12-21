"""Light / dark theme detection."""

import ctypes
import os
import sys

from .common import IS_WINDOWS


# --------------------------------------------------------------------------
# Light / dark theme
# --------------------------------------------------------------------------

THEME_LIGHT, THEME_DARK = "Light", "Dark"
THEME_SYSTEM = "Match Windows" if IS_WINDOWS else "Match system"
THEMES = [THEME_LIGHT, THEME_DARK, THEME_SYSTEM]
SYSTEM_THEME_NAMES = ("Match Windows", "Match system")  # either may be in saved settings

DARK = {
    'bg': '#202124', 'field': '#2b2c30', 'button': '#34363b', 'active': '#3f4248',
    'fg': '#e8e8e8', 'muted': '#9aa0a6', 'disabled': '#6b6f75', 'border': '#45484e',
    'select': '#264f78', 'preview': '#6cb4ff',
}


def system_uses_dark():
    """True if the desktop is set to a dark theme (Windows, or Linux GNOME/GTK)."""
    if not IS_WINDOWS:
        return _linux_uses_dark()
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
    except Exception:
        return False


def _linux_uses_dark():
    import subprocess

    def gsetting(key):
        try:
            r = subprocess.run(['gsettings', 'get', 'org.gnome.desktop.interface', key],
                               capture_output=True, text=True, timeout=1)
            return r.stdout.strip().strip("'").lower()
        except Exception:
            return ''

    if gsetting('color-scheme') == 'prefer-dark':
        return True
    names = [gsetting('gtk-theme')]
    try:  # GTK settings file (used by Raspberry Pi OS and others)
        ini = os.path.join(os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config'),
                           'gtk-3.0', 'settings.ini')
        with open(ini, encoding='utf-8') as f:
            for line in f:
                k, _, v = line.partition('=')
                k, v = k.strip(), v.strip().lower()
                if k == 'gtk-application-prefer-dark-theme' and v in ('1', 'true'):
                    return True
                if k == 'gtk-theme-name':
                    names.append(v)
    except OSError:
        pass
    # e.g. "Adwaita-dark", or "PiXnoir" (Raspberry Pi OS dark theme)
    return any('dark' in n or 'noir' in n for n in names)


def set_dark_title_bar(window, dark):
    """Ask Windows 10/11 to draw this window's title bar dark (or light)."""
    if sys.platform != 'win32':
        return
    try:
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        val = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (newer, older builds)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val),
                                                          ctypes.sizeof(val)) == 0:
                break
        # redraw the frame now: SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER
        ctypes.windll.user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x20 | 0x2 | 0x1 | 0x4)
    except Exception:
        pass
